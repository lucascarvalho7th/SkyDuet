"""Teste de voz do Freefall: grave uma frase e veja como cada modelo local a entende.
Tudo roda no seu computador; nada é enviado para a internet.
Uso:  .venv\\Scripts\\python.exe teste_voz.py"""
import os, queue, sys, threading, time, wave
import numpy as np
import sounddevice as sd
from freefall.audio import local_speech

RATE = 16000
MODELOS = [m for m in ("parakeet:v3", "whisper:small", "whisper:turbo") if local_speech.installed(m)]
PASTA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "teste_voz_gravacoes")
os.makedirs(PASTA, exist_ok=True)
LOG = os.path.join(PASTA, "resultados.txt")

print("Carregando modelos:", ", ".join(MODELOS), "...")
modelos = {m: local_speech.Model(m) for m in MODELOS}
for m in modelos.values():
    m.transcribe(np.zeros(RATE // 2, dtype=np.int16).tobytes(), RATE, "pt")

n = 0
while True:
    cmd = input("\nAperte ENTER para começar a gravar (ou digite S e ENTER para sair): ").strip().lower()
    if cmd == "s":
        break
    q: queue.Queue = queue.Queue()
    stop = threading.Event()
    with sd.InputStream(samplerate=RATE, channels=1, dtype="int16", callback=lambda d, f, t, s: q.put(d[:, 0].copy())):
        print(">>> GRAVANDO... fale agora e aperte ENTER quando terminar.")
        input()
    chunks = []
    while not q.empty():
        chunks.append(q.get())
    pcm = np.concatenate(chunks) if chunks else np.zeros(0, np.int16)
    n += 1
    arq = os.path.join(PASTA, f"frase_{time.strftime('%H%M%S')}.wav")
    with wave.open(arq, "wb") as f:
        f.setnchannels(1); f.setsampwidth(2); f.setframerate(RATE); f.writeframes(pcm.tobytes())
    linhas = [f"=== frase {n} ({len(pcm)/RATE:.1f}s de áudio, {os.path.basename(arq)})"]
    print(linhas[0])
    for nome, m in modelos.items():
        t0 = time.perf_counter()
        texto = m.transcribe(pcm.tobytes(), RATE, "pt")
        linha = f"  {nome:14} {time.perf_counter()-t0:5.1f}s  {texto}"
        print(linha); linhas.append(linha)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write("\n".join(linhas) + "\n")
print(f"\nResultados salvos em {LOG}")
