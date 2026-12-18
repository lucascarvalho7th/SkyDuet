//! Ajuste local (Jarvis): `freefall-uia`, um ajudante de UI Automation para o
//! laço de voz em Python (`freefall run`). Ele mantém um `WinAx` vivo e conversa
//! por linhas JSON em stdin/stdout (uma resposta por pedido, na mesma ordem):
//!
//!   {"op":"ping"}                                   -> {"ok":true}
//!   {"op":"tree","region":[x,y,w,h],"frame":[w,h]}  -> a tabela de elementos da
//!       janela que está na frente, no formato de `ax.elements`
//!       ({table, frame_seq, frame, elements, truncated}) mais "app" e "ms"
//!   {"op":"act","table":"t3","n":7,"action":"press"|"focus","element":{...}}
//!       -> {"ok":true,"how":"ax-press"|"ax-focus"} ou {"error":"stale_target"...}
//!       Quando a ação foi um foco ("ax-focus"), a resposta só é ok, e traz
//!       "focused":true, depois de conferir que o foco do teclado está mesmo
//!       no elemento; senão {"error":"ax_focus_failed: ..."} (o Python não
//!       digita nada sem essa confirmação).
//!
//! O id de cada tabela traz uma marca do processo ("t<pid>x<marca>-<n>"): um
//! ajudante reaberto nunca repete o id de uma tabela do anterior.
//!
//! Todo pedido pode trazer "id"; a resposta devolve o mesmo valor. Um erro vira
//! {"error":"..."} e o ajudante continua rodando; fim de stdin encerra.
//!
//! Nada aqui move o ponteiro nem manda teclas: a leitura é só leitura, e `act`
//! usa os padrões da UI Automation (Invoke, Toggle, SetFocus...) escolhidos em
//! `uia::plan_act`. Campos de senha nunca entram na tabela nem recebem ação
//! (regras de `privacy::element_table` e `uia::plan_act`, sem mudança).
//! Antes de agir a árvore é lida de novo e o elemento precisa continuar igual
//! (papel, nomes e retângulo com 1 px de folga), como em
//! `clients/core/src/session.rs` (`run_element`).

use freefall_client_core::protocol::AxElement;
use serde_json::{Value, json};

/// Quantas tabelas ficam guardadas para um `act` posterior.
const KEEP_TABLES: usize = 8;

#[cfg(not(windows))]
fn main() {
    eprintln!("freefall-uia usa a UI Automation do Windows; só roda no Windows");
    std::process::exit(2);
}

#[cfg(windows)]
fn main() {
    std::process::exit(app::run());
}

/// O mesmo elemento de antes: papel, nomes e retângulo (1 px de folga).
/// Igual ao `same` de `run_element` no cliente.
fn same_element(e: &AxElement, el: &AxElement) -> bool {
    e.role == el.role
        && (
            e.title.as_ref(),
            e.label.as_ref(),
            e.placeholder.as_ref(),
            e.id.as_ref(),
        ) == (
            el.title.as_ref(),
            el.label.as_ref(),
            el.placeholder.as_ref(),
            el.id.as_ref(),
        )
        && (e.x - el.x).abs() <= 1
        && (e.y - el.y).abs() <= 1
        && (e.w - el.w).abs() <= 1
        && (e.h - el.h).abs() <= 1
}

/// O elemento que o Python mandou junto (opcional) bate com o guardado?
/// O Python limpa e corta os textos, então só papel e retângulo são conferidos.
/// Sem o campo, ou sem as chaves, nada a conferir.
fn hint_matches(stored: &AxElement, hint: Option<&Value>) -> bool {
    let Some(h) = hint.and_then(Value::as_object) else {
        return true;
    };
    if let Some(role) = h.get("role").and_then(Value::as_str)
        && role != stored.role
    {
        return false;
    }
    [("x", stored.x), ("y", stored.y), ("w", stored.w), ("h", stored.h)]
        .iter()
        .all(|(k, v)| h.get(*k).and_then(Value::as_i64).is_none_or(|got| got == *v))
}

/// Quem está com o foco do teclado (ou um ancestral dele): processo, papel e
/// retângulo já em pixels da imagem, como na tabela.
#[derive(Debug, Clone, PartialEq)]
struct Focused {
    pid: u32,
    role: String,
    rect: [i64; 4],
}

/// O foco do teclado está mesmo em `el`? `chain[0]` é o elemento com foco e os
/// seguintes são os ancestrais dele, do mais perto ao mais longe.
///
/// Vale quando o próprio elemento com foco é `el` (mesmo processo, papel e
/// retângulo com 1 px de folga). Uma única exceção: uma caixa de combinação
/// editável entrega o foco ao campo de texto de dentro dela; aí o campo com
/// foco precisa estar dentro do retângulo de `el` e `el` ser um ancestral
/// próximo. Qualquer outra coisa (foco em outro campo, em outra janela, em
/// lugar nenhum) é não: quem chamou não pode digitar.
fn focus_confirmed(el: &AxElement, pid: u32, chain: &[Focused]) -> bool {
    let near = |a: i64, b: i64| (a - b).abs() <= 1;
    let is_el = |f: &Focused| {
        f.pid == pid
            && f.role == el.role
            && near(f.rect[0], el.x)
            && near(f.rect[1], el.y)
            && near(f.rect[2], el.w)
            && near(f.rect[3], el.h)
    };
    let Some(first) = chain.first() else {
        return false;
    };
    if is_el(first) {
        return true;
    }
    let inside = first.rect[0] >= el.x - 1
        && first.rect[1] >= el.y - 1
        && first.rect[0] + first.rect[2] <= el.x + el.w + 1
        && first.rect[1] + first.rect[3] <= el.y + el.h + 1;
    el.role == "combobox" && first.role == "field" && first.pid == pid && inside && chain[1..].iter().any(is_el)
}

/// O id de uma tabela: "t<pid>x<marca>-<n>". `marca` muda a cada processo do
/// ajudante (hora de início), então um id antigo nunca nomeia uma tabela de
/// um ajudante reaberto, mesmo que o Windows reuse o pid.
fn table_id(pid: u32, stamp: u64, serial: u64) -> String {
    format!("t{pid:x}x{:x}-{serial}", stamp & 0xff_ffff)
}

/// "C:\\Program Files\\App\\app.exe" -> "app.exe".
fn exe_name(path: &str) -> String {
    path.rsplit(['\\', '/']).next().unwrap_or(path).to_string()
}

/// `[x, y, w, h]` com largura e altura positivas.
fn parse_region(v: Option<&Value>) -> Result<[f64; 4], String> {
    let a = v.and_then(Value::as_array).ok_or("bad_request: region")?;
    if a.len() != 4 {
        return Err("bad_request: region".into());
    }
    let mut out = [0f64; 4];
    for (i, x) in a.iter().enumerate() {
        out[i] = x.as_f64().filter(|f| f.is_finite()).ok_or("bad_request: region")?;
    }
    if out[2] <= 0.0 || out[3] <= 0.0 {
        return Err("bad_request: region".into());
    }
    Ok(out)
}

/// `[w, h]` em pixels da imagem que o modelo vê.
fn parse_frame(v: Option<&Value>) -> Result<[u32; 2], String> {
    let a = v.and_then(Value::as_array).ok_or("bad_request: frame")?;
    if a.len() != 2 {
        return Err("bad_request: frame".into());
    }
    let mut out = [0u32; 2];
    for (i, x) in a.iter().enumerate() {
        out[i] = x
            .as_u64()
            .filter(|n| *n > 0 && *n <= 65_535)
            .ok_or("bad_request: frame")? as u32;
    }
    Ok(out)
}

/// A resposta de `tree`, no formato que `freefall.elements.parse_table` aceita.
fn tree_reply(
    table: &str,
    frame_seq: u64,
    frame: [u32; 2],
    elements: &[AxElement],
    truncated: bool,
    app: &str,
    ms: u64,
) -> Value {
    json!({
        "table": table,
        "frame_seq": frame_seq,
        "frame": frame,
        "elements": elements,
        "truncated": truncated,
        "app": app,
        "ms": ms,
    })
}

/// Copia o "id" do pedido para a resposta.
fn with_id(mut reply: Value, id: Option<&Value>) -> Value {
    if let (Some(id), Some(o)) = (id, reply.as_object_mut()) {
        o.insert("id".into(), id.clone());
    }
    reply
}

#[cfg(windows)]
mod app {
    use std::collections::VecDeque;
    use std::io::{BufRead, Write};
    use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

    use freefall_client_core::backend::{Accessibility, AxAction};
    use freefall_client_core::privacy::{self, TargetBinding};
    use freefall_client_core::protocol::AxElement;
    use freefall_windows::uia;
    use freefall_windows::win::{self, ax::WinAx, probe};
    use serde_json::{Value, json};
    use windows::Win32::System::Com::{CLSCTX_INPROC_SERVER, CoCreateInstance};
    use windows::Win32::UI::Accessibility::{CUIAutomation, IUIAutomation};
    use windows::Win32::UI::WindowsAndMessaging::GetForegroundWindow;

    use super::{
        Focused, KEEP_TABLES, exe_name, focus_confirmed, hint_matches, parse_frame, parse_region, same_element,
        table_id, tree_reply, with_id,
    };

    /// Quantos ancestrais do elemento com foco são olhados.
    const FOCUS_ANCESTORS: usize = 3;
    /// Quantas vezes, e de quanto em quanto tempo, o foco é conferido depois
    /// de um SetFocus (o foco pode chegar um instante depois da resposta).
    const FOCUS_TRIES: u32 = 10;
    const FOCUS_STEP: Duration = Duration::from_millis(25);

    struct Table {
        id: String,
        binding: TargetBinding,
        region: [f64; 4],
        frame: [u32; 2],
        elements: Vec<AxElement>,
    }

    struct Helper {
        ax: WinAx,
        /// Só para perguntar quem está com o foco do teclado (`focus_chain`).
        uia: IUIAutomation,
        /// Marca deste processo nos ids de tabela (`table_id`).
        stamp: u64,
        serial: u64,
        tables: VecDeque<Table>,
    }

    /// O processo dono da janela que está na frente (o de um app da Store, não
    /// o do ApplicationFrameHost).
    fn foreground() -> Result<TargetBinding, String> {
        // SAFETY: consulta sem argumentos; devolve nulo quando não há janela na frente.
        let h = unsafe { GetForegroundWindow() };
        if h.0.is_null() {
            return Err("no_foreground_window".into());
        }
        let (pid, _) = probe::owner_of(h);
        if pid == 0 {
            return Err("no_foreground_window".into());
        }
        let start_time = probe::start_time(pid).ok_or("foreground_unreadable: o processo não pôde ser aberto")?;
        Ok(TargetBinding { pid, start_time })
    }

    impl Helper {
        fn tree(&mut self, req: &Value) -> Result<Value, String> {
            let region = parse_region(req.get("region"))?;
            let frame = parse_frame(req.get("frame"))?;
            let seq = req.get("seq").and_then(Value::as_u64).unwrap_or(0);
            let t0 = Instant::now();
            let binding = foreground()?;
            let tree = self.ax.tree(binding, region, frame)?;
            let (elements, truncated) = privacy::element_table(&tree, binding, frame);
            let ms = t0.elapsed().as_millis() as u64;
            let app = probe::image_path(binding.pid)
                .map(|p| exe_name(&p))
                .unwrap_or_default();
            self.serial += 1;
            let id = table_id(std::process::id(), self.stamp, self.serial);
            let reply = tree_reply(&id, seq, frame, &elements, truncated, &app, ms);
            self.tables.push_back(Table {
                id,
                binding,
                region,
                frame,
                elements,
            });
            while self.tables.len() > KEEP_TABLES {
                self.tables.pop_front();
            }
            Ok(reply)
        }

        fn act(&mut self, req: &Value) -> Result<Value, String> {
            let table = req.get("table").and_then(Value::as_str).ok_or("bad_request: table")?;
            let n = req.get("n").and_then(Value::as_u64).ok_or("bad_request: n")? as u32;
            let action = match req.get("action").and_then(Value::as_str) {
                Some("press") => AxAction::Press,
                Some("focus") => AxAction::Focus,
                // Texto é digitado pelo teclado no Python (ValuePattern.SetValue
                // não gera eventos de tecla); aqui só pressionar e focar.
                _ => return Err("bad_request: action".into()),
            };
            let t = self.tables.iter().find(|t| t.id == table).ok_or("stale_target")?;
            let el = t
                .elements
                .iter()
                .find(|e| e.n == Some(n))
                .cloned()
                .ok_or("stale_target")?;
            if !hint_matches(&el, req.get("element")) {
                return Err("stale_target".into());
            }
            let (binding, region, frame) = (t.binding, t.region, t.frame);
            // A janela na frente tem de ser do mesmo app que a tabela descreve:
            // se outro app tomou a frente, o que o modelo viu já não vale.
            if foreground().ok() != Some(binding) {
                return Err("stale_target".into());
            }
            // Lê de novo: o elemento precisa estar lá, igual.
            let tree = self.ax.tree(binding, region, frame)?;
            let (now, _) = privacy::element_table(&tree, binding, frame);
            let current = now.into_iter().find(|e| same_element(e, &el)).ok_or("stale_target")?;
            if current.enabled == Some(false) && action != AxAction::Focus {
                return Err("element_disabled".into());
            }
            let how = self.ax.act(binding, &current, &action)?;
            if how == "ax-focus" {
                // SetFocus devolver sucesso não garante que o foco mudou (um
                // elemento que não aceita foco, uma janela atrás de um diálogo
                // modal, outra janela do mesmo app). O Python digita logo
                // depois: só responde ok com o foco conferido.
                let ok = (0..FOCUS_TRIES).any(|i| {
                    if i > 0 {
                        std::thread::sleep(FOCUS_STEP);
                    }
                    focus_confirmed(&current, binding.pid, &self.focus_chain(region, frame))
                });
                if !ok {
                    return Err(
                        "ax_focus_failed: the element did not take keyboard focus; nothing was typed. Click it by coordinates instead"
                            .into(),
                    );
                }
                return Ok(json!({ "ok": true, "how": how, "focused": true }));
            }
            Ok(json!({ "ok": true, "how": how }))
        }

        /// O elemento com o foco do teclado e alguns ancestrais, em pixels da
        /// imagem. Vazio quando não deu para ler (conta como "sem foco").
        fn focus_chain(&self, region: [f64; 4], frame: [u32; 2]) -> Vec<Focused> {
            let mut out = Vec::new();
            // SAFETY: leituras de propriedades em elementos vivos do cliente
            // de UI Automation desta thread; toda falha encerra a leitura.
            unsafe {
                let Ok(mut e) = self.uia.GetFocusedElement() else {
                    return out;
                };
                let walker = self.uia.ControlViewWalker().ok();
                for _ in 0..=FOCUS_ANCESTORS {
                    let Ok(r) = e.CurrentBoundingRectangle() else { break };
                    let screen = [
                        r.left as f64,
                        r.top as f64,
                        (r.right - r.left) as f64,
                        (r.bottom - r.top) as f64,
                    ];
                    out.push(Focused {
                        pid: e.CurrentProcessId().unwrap_or(0) as u32,
                        role: uia::role(e.CurrentControlType().map(|c| c.0).unwrap_or(0)).to_string(),
                        rect: uia::frame_rect(screen, region, frame),
                    });
                    let Some(w) = &walker else { break };
                    match w.GetParentElement(&e) {
                        Ok(p) => e = p,
                        Err(_) => break, // chegou à raiz
                    }
                }
            }
            out
        }

        fn handle(&mut self, req: &Value) -> Result<Value, String> {
            match req.get("op").and_then(Value::as_str) {
                Some("ping") => Ok(json!({ "ok": true })),
                Some("tree") => self.tree(req),
                Some("act") => self.act(req),
                _ => Err("bad_request: op".into()),
            }
        }
    }

    pub fn run() -> i32 {
        let ax = win::init().and_then(|()| WinAx::new(false)).and_then(|ax| {
            // SAFETY: COM já foi iniciado por win::init.
            let uia: IUIAutomation = unsafe { CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER) }
                .map_err(|e| format!("uia: CUIAutomation: {e}"))?;
            Ok((ax, uia))
        });
        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| (d.as_nanos() / 100) as u64) // relógio do Windows: passos de 100 ns
            .unwrap_or(0);
        let mut helper = match ax {
            Ok((ax, uia)) => Helper {
                ax,
                uia,
                stamp,
                serial: 0,
                tables: VecDeque::new(),
            },
            Err(e) => {
                eprintln!("freefall-uia: {e}");
                return 1;
            }
        };
        let stdin = std::io::stdin();
        let mut out = std::io::stdout().lock();
        for line in stdin.lock().lines() {
            let Ok(line) = line else { break };
            let line = line.trim();
            if line.is_empty() {
                continue;
            }
            let (reply, id) = match serde_json::from_str::<Value>(line) {
                Ok(req) => {
                    let reply = helper.handle(&req).unwrap_or_else(|e| json!({ "error": e }));
                    (reply, req.get("id").cloned())
                }
                Err(e) => (json!({ "error": format!("bad_request: {e}") }), None),
            };
            let reply = with_id(reply, id.as_ref());
            if writeln!(out, "{reply}").and_then(|()| out.flush()).is_err() {
                break; // quem lia foi embora
            }
        }
        0
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn el(role: &str, title: &str, rect: [i64; 4]) -> AxElement {
        AxElement {
            n: Some(1),
            role: role.into(),
            title: Some(title.into()),
            x: rect[0],
            y: rect[1],
            w: rect[2],
            h: rect[3],
            ..Default::default()
        }
    }

    #[test]
    fn same_element_allows_one_pixel() {
        let a = el("button", "Salvar", [10, 20, 80, 24]);
        assert!(same_element(&el("button", "Salvar", [11, 19, 80, 25]), &a));
        assert!(!same_element(&el("button", "Salvar", [12, 20, 80, 24]), &a));
        assert!(!same_element(&el("button", "Excluir", [10, 20, 80, 24]), &a));
        assert!(!same_element(&el("link", "Salvar", [10, 20, 80, 24]), &a));
        let mut other = a.clone();
        other.id = Some("btn-save".into());
        assert!(!same_element(&other, &a));
        // O número e o valor não entram: a tabela nova pode renumerar.
        let mut renumbered = a.clone();
        renumbered.n = Some(9);
        renumbered.value = Some("x".into());
        assert!(same_element(&renumbered, &a));
    }

    #[test]
    fn hint_checks_role_and_rect_only() {
        let a = el("button", "Salvar", [10, 20, 80, 24]);
        assert!(hint_matches(&a, None));
        assert!(hint_matches(&a, Some(&json!({}))));
        assert!(hint_matches(
            &a,
            Some(&json!({"role": "button", "title": "outro texto", "x": 10, "y": 20, "w": 80, "h": 24}))
        ));
        assert!(!hint_matches(&a, Some(&json!({"role": "link"}))));
        assert!(!hint_matches(&a, Some(&json!({"role": "button", "x": 11}))));
    }

    #[test]
    fn parses_region_and_frame() {
        assert_eq!(
            parse_region(Some(&json!([-1920, 0, 3840.0, 1080]))),
            Ok([-1920.0, 0.0, 3840.0, 1080.0])
        );
        assert!(parse_region(Some(&json!([0, 0, 0, 1080]))).is_err());
        assert!(parse_region(Some(&json!([0, 0, 10]))).is_err());
        assert!(parse_region(None).is_err());
        assert_eq!(parse_frame(Some(&json!([1568, 441]))), Ok([1568, 441]));
        assert!(parse_frame(Some(&json!([0, 441]))).is_err());
        assert!(parse_frame(Some(&json!([1568.5, 441]))).is_err());
        assert!(parse_frame(Some(&json!("x"))).is_err());
    }

    #[test]
    fn tree_reply_has_the_ax_elements_shape() {
        let v = tree_reply(
            "t1",
            7,
            [800, 600],
            &[el("button", "OK", [1, 2, 3, 4])],
            false,
            "notepad.exe",
            12,
        );
        assert_eq!(v["table"], "t1");
        assert_eq!(v["frame_seq"], 7);
        assert_eq!(v["frame"], json!([800, 600]));
        assert_eq!(
            v["elements"][0],
            json!({"n": 1, "role": "button", "title": "OK", "x": 1, "y": 2, "w": 3, "h": 4})
        );
        assert_eq!(v["truncated"], false);
        assert_eq!(v["app"], "notepad.exe");
        assert_eq!(with_id(v, Some(&json!(5)))["id"], 5);
    }

    fn focused(pid: u32, role: &str, rect: [i64; 4]) -> Focused {
        Focused {
            pid,
            role: role.into(),
            rect,
        }
    }

    #[test]
    fn focus_is_confirmed_only_on_the_element_itself() {
        let field = el("field", "Histórico", [100, 50, 200, 24]);
        // O próprio campo, com 1 px de folga.
        assert!(focus_confirmed(&field, 7, &[focused(7, "field", [101, 50, 200, 23])]));
        // Outro campo do mesmo app: o foco não mudou.
        assert!(!focus_confirmed(&field, 7, &[focused(7, "field", [100, 90, 200, 24])]));
        // Mesmo lugar, outro processo ou outro papel.
        assert!(!focus_confirmed(&field, 7, &[focused(8, "field", [100, 50, 200, 24])]));
        assert!(!focus_confirmed(&field, 7, &[focused(7, "button", [100, 50, 200, 24])]));
        // Ninguém com foco (ou não deu para ler).
        assert!(!focus_confirmed(&field, 7, &[]));
        // Ser ancestral de quem tem foco não basta para um campo ou documento.
        let doc = el("document", "Página", [0, 0, 800, 600]);
        let chain = [focused(7, "field", [10, 10, 100, 20]), focused(7, "document", [0, 0, 800, 600])];
        assert!(!focus_confirmed(&doc, 7, &chain));
        assert!(focus_confirmed(&doc, 7, &chain[1..]));
    }

    #[test]
    fn an_editable_combobox_may_hand_focus_to_its_inner_field() {
        let combo = el("combobox", "Conta", [100, 50, 200, 24]);
        let inner = focused(7, "field", [102, 52, 170, 20]);
        let me = focused(7, "combobox", [100, 50, 200, 24]);
        assert!(focus_confirmed(&combo, 7, &[inner.clone(), me.clone()]));
        assert!(focus_confirmed(&combo, 7, &[inner.clone(), focused(7, "group", [0, 0, 9, 9]), me.clone()]));
        // Sem a caixa entre os ancestrais, fora do retângulo dela, ou um botão dentro dela: não.
        assert!(!focus_confirmed(&combo, 7, &[inner.clone()]));
        assert!(!focus_confirmed(&combo, 7, &[focused(7, "field", [102, 90, 170, 20]), me.clone()]));
        assert!(!focus_confirmed(&combo, 7, &[focused(7, "button", [280, 52, 18, 20]), me.clone()]));
        assert!(!focus_confirmed(&combo, 7, &[focused(9, "field", [102, 52, 170, 20]), me]));
    }

    #[test]
    fn table_ids_differ_between_helper_processes() {
        // O mesmo número de série em dois processos (pid ou hora de início
        // diferentes) nunca dá o mesmo id; dentro de um processo o id muda a cada leitura.
        assert_ne!(table_id(100, 5, 1), table_id(101, 5, 1));
        assert_ne!(table_id(100, 5, 1), table_id(100, 6, 1));
        assert_ne!(table_id(100, 5, 1), table_id(100, 5, 2));
        // Sem confusão entre as partes: pid 0x1a + série 1 não é pid 0x1 + ...
        assert_ne!(table_id(0x1a, 0, 1), table_id(0x1, 0xa0, 1));
        let id = table_id(u32::MAX, u64::MAX, u64::MAX);
        assert!(id.len() <= 64 && id.starts_with('t') && id.chars().all(|c| c.is_ascii_graphic()));
    }

    #[test]
    fn exe_name_is_the_last_path_part() {
        assert_eq!(exe_name(r"C:\Program Files\Google\Chrome\chrome.exe"), "chrome.exe");
        assert_eq!(exe_name("notepad.exe"), "notepad.exe");
    }
}
