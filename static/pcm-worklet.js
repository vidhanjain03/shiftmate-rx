/**
 * Zone 1 · Mic capture AudioWorklet (replaces the deprecated ScriptProcessorNode).
 * Runs on the audio rendering thread, batches 128-sample render quanta into 2048-sample
 * frames (128 ms @ 16 kHz) and posts them to the main thread for VAD + PCM16 streaming.
 */
class PcmCaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.frameSize = 2048;
    this.buf = new Float32Array(this.frameSize);
    this.filled = 0;
  }

  process(inputs) {
    const channel = inputs[0] && inputs[0][0];
    if (channel) {
      let offset = 0;
      while (offset < channel.length) {
        const n = Math.min(channel.length - offset, this.frameSize - this.filled);
        this.buf.set(channel.subarray(offset, offset + n), this.filled);
        this.filled += n;
        offset += n;
        if (this.filled === this.frameSize) {
          this.port.postMessage(this.buf.slice(0));
          this.filled = 0;
        }
      }
    }
    return true;
  }
}

registerProcessor("pcm-capture", PcmCaptureProcessor);
