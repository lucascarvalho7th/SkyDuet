"""Diagnóstico da voz do Freefall: usa o MESMO microfone, o MESMO detector de fala
(EnergyVAD) e o MESMO modelo (Parakeet) do `freefall run --voice`, e mostra o que
acontece em cada etapa. Nada sai do computador. Ctrl+C para sair.
Uso:  .venv\\Scripts\\python.exe diagnostico_voz.py"""
import asyncio, time
from freefall.audio.sources import mic_chunks
from freefall.audio.vad import EnergyVAD, rms_dbfs
from freefall.audio import local_speech


async def main() -> None:
    import sounddevice as sd
    print("microfone padrão:", sd.query_devices(kind="input")["name"])
    print("carregando o Parakeet...")
    model = local_speech.Model("parakeet:v3")
    vad = EnergyVAD()
    print("\nPRONTO. Fale uma frase. A cada segundo aparece o volume (fala costuma ficar acima de -45 dB).\n")
    last, peak = time.time(), -120.0
    async for pcm, rate in mic_chunks():
        peak = max(peak, rms_dbfs(pcm))
        if time.time() - last >= 1:
            print(f"  volume máx. no último segundo: {peak:6.1f} dB | ruído de fundo estimado: {vad.noise_db:6.1f} dB"
                  f" | detector {'OUVINDO FALA' if vad._active else 'esperando'}", flush=True)
            last, peak = time.time(), -120.0
        for ev in vad.feed(pcm, emit_speech=False):
            if ev.kind == "start":
                print(">>> início de fala detectado", flush=True)
            elif ev.kind == "end":
                secs = len(ev.pcm) / 2 / rate
                t0 = time.perf_counter()
                text = await asyncio.to_thread(model.transcribe, ev.pcm, rate, "pt")
                print(f">>> fim da fala ({secs:.1f}s). Parakeet entendeu em {time.perf_counter()-t0:.1f}s: {text!r}\n", flush=True)


try:
    asyncio.run(main())
except KeyboardInterrupt:
    print("encerrado")
