class PcmStreamProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.inSampleRate = sampleRate;
    this.channels = 2;
    this.targetLatencyMs = 45;

    this.capacityFrames = Math.max(4096, Math.floor(this.inSampleRate * 0.5));
    this.leftBuf = new Float32Array(this.capacityFrames);
    this.rightBuf = new Float32Array(this.capacityFrames);
    this.writePos = 0;
    this.readPos = 0;
    this.available = 0;

    this.started = false;
    this.fadeGain = 0;
    this.fadeStep = 1 / 32;
    this.underruns = 0;
    this.overflows = 0;
    this.framesSinceStats = 0;
    this.statsIntervalFrames = Math.floor(sampleRate * 0.5);

    this.port.onmessage = (event) => {
      const msg = event.data;
      if (!msg || !msg.type) return;

      if (msg.type === 'config') {
        this.configure(msg.inSampleRate, msg.channels, msg.targetLatencyMs);
      } else if (msg.type === 'setTargetLatency') {
        if (typeof msg.targetLatencyMs === 'number' && msg.targetLatencyMs > 0) {
          this.targetLatencyMs = msg.targetLatencyMs;
        }
      } else if (msg.type === 'reset') {
        this.resetBuffer();
      } else if (msg.type === 'pcm' && msg.buffer) {
        this.pushPcm(msg.buffer);
      }
    };
  }

  configure(inSampleRate, channels, targetLatencyMs) {
    this.inSampleRate = inSampleRate || sampleRate;
    this.channels = channels === 1 ? 1 : 2;
    if (typeof targetLatencyMs === 'number' && targetLatencyMs > 0) {
      this.targetLatencyMs = targetLatencyMs;
    }
    this.capacityFrames = Math.max(4096, Math.floor(this.inSampleRate * 0.5));
    this.leftBuf = new Float32Array(this.capacityFrames);
    this.rightBuf = new Float32Array(this.capacityFrames);
    this.resetBuffer();
  }

  resetBuffer() {
    this.writePos = 0;
    this.readPos = 0;
    this.available = 0;
    this.started = false;
    this.fadeGain = 0;
  }

  pushPcm(arrayBuffer) {
    const view = new Int16Array(arrayBuffer);
    const ch = this.channels;
    const frames = Math.floor(view.length / ch);
    if (frames <= 0) return;

    const cap = this.capacityFrames;
    const inv = 1 / 32768;

    for (let i = 0; i < frames; i++) {
      const l = view[i * ch] * inv;
      const r = ch === 2 ? view[i * ch + 1] * inv : l;
      this.leftBuf[this.writePos] = l;
      this.rightBuf[this.writePos] = r;
      this.writePos++;
      if (this.writePos >= cap) this.writePos = 0;
    }

    this.available += frames;
    if (this.available > cap) {
      const drop = this.available - cap;
      this.readPos = (this.readPos + drop) % cap;
      this.available = cap;
      this.overflows++;
    }
  }

  process(_inputs, outputs) {
    const output = outputs[0];
    if (!output || output.length === 0) return true;

    const outL = output[0];
    const outR = output.length > 1 ? output[1] : null;
    const blockLen = outL.length;
    const cap = this.capacityFrames;

    const targetFrames = Math.max(64, (this.inSampleRate * this.targetLatencyMs) / 1000);
    const minFrames = Math.max(32, Math.floor(this.inSampleRate * 0.004));
    const maxFrames = Math.max(targetFrames * 2.5, targetFrames + this.inSampleRate * 0.08);
    const baseStep = this.inSampleRate / sampleRate;

    if (!this.started) {
      if (this.available >= targetFrames) {
        this.started = true;
        this.fadeGain = 0;
      } else {
        outL.fill(0);
        if (outR) outR.fill(0);
        this.maybeSendStats(blockLen);
        return true;
      }
    }

    if (this.available > maxFrames) {
      const skip = this.available - targetFrames;
      this.readPos = (this.readPos + skip) % cap;
      this.available = targetFrames;
      this.fadeGain = 0;
      this.overflows++;
    }

    const error = (this.available - targetFrames) / targetFrames;
    const rateAdjust = Math.max(0.994, Math.min(1.006, 1.0 + error * 0.004));
    const step = baseStep * rateAdjust;

    for (let i = 0; i < blockLen; i++) {
      if (this.available < 2) {
        // Underrun: fade out gracefully and wait for refill
        if (this.fadeGain > 0) {
          this.fadeGain = Math.max(0, this.fadeGain - this.fadeStep);
          const idx = Math.floor(this.readPos) % cap;
          outL[i] = this.leftBuf[idx] * this.fadeGain;
          if (outR) outR[i] = this.rightBuf[idx] * this.fadeGain;
        } else {
          outL[i] = 0;
          if (outR) outR[i] = 0;
        }
        if (this.available < minFrames) {
          this.started = false;
          this.underruns++;
          for (let j = i + 1; j < blockLen; j++) {
            outL[j] = 0;
            if (outR) outR[j] = 0;
          }
          break;
        }
        continue;
      }

      const i0 = Math.floor(this.readPos) % cap;
      const i1 = (i0 + 1) % cap;
      const frac = this.readPos - Math.floor(this.readPos);

      let l = this.leftBuf[i0] + (this.leftBuf[i1] - this.leftBuf[i0]) * frac;
      let r = this.rightBuf[i0] + (this.rightBuf[i1] - this.rightBuf[i0]) * frac;

      if (this.fadeGain < 1) {
        this.fadeGain = Math.min(1, this.fadeGain + this.fadeStep);
        l *= this.fadeGain;
        r *= this.fadeGain;
      }

      outL[i] = l;
      if (outR) outR[i] = r;

      this.readPos += step;
      if (this.readPos >= cap) this.readPos -= cap;
      this.available -= step;
      if (this.available < 0) this.available = 0;
    }

    this.maybeSendStats(blockLen);
    return true;
  }

  maybeSendStats(blockLen) {
    this.framesSinceStats += blockLen;
    if (this.framesSinceStats >= this.statsIntervalFrames) {
      this.framesSinceStats = 0;
      const bufferedMs = (this.available / this.inSampleRate) * 1000;
      this.port.postMessage({
        type: 'stats',
        bufferedMs: Math.round(bufferedMs * 10) / 10,
        underruns: this.underruns,
        overflows: this.overflows,
      });
    }
  }
}

registerProcessor('pcm-stream-processor', PcmStreamProcessor);

