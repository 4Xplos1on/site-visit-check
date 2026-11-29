/* SiteGate Browser WAV Recorder (Step 2 Unknown #8 + Demo-First Plan L49)
 *
 * Pure, dependency-free browser JS helper exporting window.SiteGateWavRecorder
 * (and CommonJS module.exports for Node.js unit testing).
 *
 * Why this exists:
 * - iOS Safari records MediaRecorder as audio/mp4 (AAC) and Android Chrome records
 *   audio/webm (Opus), while Gradium REST ASR (POST /api/speech/asr) accepts
 *   WAV, PCM, Ogg Opus, ulaw, and alaw (see kb/providers/gradium.md).
 * - Capturing mono PCM directly via MediaDevices + Web Audio API AudioContext and
 *   encoding a canonical 16 kHz, 16-bit signed LE mono RIFF/WAVE Blob + base64
 *   in the browser works on iOS Safari & Android Chrome with ZERO server ffmpeg.
 * - Strict recording consent guard (Section 201 StGB + EU AI Act Art. 50):
 *   refuses to open the microphone unless options.consent === true.
 * - Clean mic track & AudioContext teardown on stop(), cancel(), and every error path.
 */
(function (root) {
  'use strict';

  var TARGET_SAMPLE_RATE = 16000;
  var CHANNELS = 1;
  var BITS_PER_SAMPLE = 16;
  var DEFAULT_MAX_DURATION_MS = 60000;
  var SCRIPT_BUFFER_SIZE = 4096;

  var BASE64_ALPHABET =
    'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';

  function makeCodedError(code, message) {
    var err = new Error(message);
    err.code = code;
    return err;
  }

  /**
   * Concatenate an array of Float32Array chunks into one contiguous Float32Array.
   * @param {Float32Array[]} chunks
   * @returns {Float32Array}
   */
  function mergeFloat32Chunks(chunks) {
    if (!Array.isArray(chunks) || chunks.length === 0) {
      return new Float32Array(0);
    }
    var totalLength = 0;
    var i;
    for (i = 0; i < chunks.length; i++) {
      if (chunks[i] && chunks[i].length) {
        totalLength += chunks[i].length;
      }
    }
    var merged = new Float32Array(totalLength);
    var offset = 0;
    for (i = 0; i < chunks.length; i++) {
      var c = chunks[i];
      if (c && c.length) {
        merged.set(c, offset);
        offset += c.length;
      }
    }
    return merged;
  }

  /**
   * Pure deterministic resampler for mono Float32 PCM.
   * Uses anti-aliased bin averaging when downsampling (e.g. 48 kHz / 44.1 kHz -> 16 kHz)
   * and linear interpolation if upsampling.
   *
   * @param {Float32Array|number[]} samples
   * @param {number} inputSampleRate
   * @param {number} outputSampleRate
   * @returns {Float32Array}
   */
  function downsampleFloat32(samples, inputSampleRate, outputSampleRate) {
    var inRate = Number(inputSampleRate);
    var outRate = Number(outputSampleRate || TARGET_SAMPLE_RATE);
    if (!Number.isFinite(inRate) || inRate <= 0) {
      throw new RangeError('inputSampleRate must be a positive finite number');
    }
    if (!Number.isFinite(outRate) || outRate <= 0) {
      throw new RangeError('outputSampleRate must be a positive finite number');
    }
    var len = samples && samples.length ? samples.length : 0;
    if (len === 0) {
      return new Float32Array(0);
    }
    if (inRate === outRate) {
      var copy = new Float32Array(len);
      for (var k = 0; k < len; k++) {
        var v = samples[k];
        copy[k] = Number.isFinite(v) ? v : 0;
      }
      return copy;
    }

    var ratio = inRate / outRate;
    var outLen = Math.max(1, Math.round(len / ratio));
    var result = new Float32Array(outLen);

    if (outRate < inRate) {
      // Box-filter averaging across each source bin to suppress high-frequency aliasing.
      var offsetBuffer = 0;
      for (var i = 0; i < outLen; i++) {
        var nextOffset = Math.min(len, Math.round((i + 1) * ratio));
        if (nextOffset <= offsetBuffer) {
          nextOffset = Math.min(len, offsetBuffer + 1);
        }
        var sum = 0;
        var count = 0;
        for (var j = offsetBuffer; j < nextOffset; j++) {
          var s = samples[j];
          sum += Number.isFinite(s) ? s : 0;
          count++;
        }
        result[i] = count > 0 ? sum / count : 0;
        offsetBuffer = nextOffset;
      }
      return result;
    }

    // Linear interpolation when upsampling.
    for (var u = 0; u < outLen; u++) {
      var srcPos = u * ratio;
      var idx0 = Math.floor(srcPos);
      var idx1 = Math.min(len - 1, idx0 + 1);
      var frac = srcPos - idx0;
      var a = Number.isFinite(samples[idx0]) ? samples[idx0] : 0;
      var b = Number.isFinite(samples[idx1]) ? samples[idx1] : 0;
      result[u] = a + (b - a) * frac;
    }
    return result;
  }

  function writeAscii(view, byteOffset, str) {
    for (var i = 0; i < str.length; i++) {
      view.setUint8(byteOffset + i, str.charCodeAt(i) & 0xff);
    }
  }

  /**
   * Pure unit-testable RIFF/WAVE 16-bit signed LE mono PCM encoder.
   *
   * @param {Float32Array|number[]} float32Samples Mono float samples in [-1, 1]
   * @param {number} [sampleRate=16000] Positive integer Hz (e.g. 16000)
   * @returns {Uint8Array} Canonical 44-byte RIFF/WAVE header + 16-bit LE PCM payload
   */
  function encodePCM16ToWav(float32Samples, sampleRate) {
    var rate = sampleRate === undefined ? TARGET_SAMPLE_RATE : Number(sampleRate);
    if (!Number.isFinite(rate) || rate <= 0 || Math.floor(rate) !== rate) {
      throw new RangeError('sampleRate must be a positive integer');
    }

    var numSamples = float32Samples && float32Samples.length ? float32Samples.length : 0;
    var bytesPerSample = BITS_PER_SAMPLE / 8; // 2
    var blockAlign = CHANNELS * bytesPerSample; // 2
    var byteRate = rate * blockAlign;
    var dataByteLength = numSamples * bytesPerSample;
    var buffer = new ArrayBuffer(44 + dataByteLength);
    var view = new DataView(buffer);

    // RIFF chunk descriptor
    writeAscii(view, 0, 'RIFF');
    view.setUint32(4, 36 + dataByteLength, true);
    writeAscii(view, 8, 'WAVE');

    // fmt sub-chunk (PCM = 1)
    writeAscii(view, 12, 'fmt ');
    view.setUint32(16, 16, true); // Subchunk1Size for PCM
    view.setUint16(20, 1, true); // AudioFormat = 1 (linear PCM)
    view.setUint16(22, CHANNELS, true); // NumChannels = 1 (mono)
    view.setUint32(24, rate, true); // SampleRate
    view.setUint32(28, byteRate, true); // ByteRate
    view.setUint16(32, blockAlign, true); // BlockAlign
    view.setUint16(34, BITS_PER_SAMPLE, true); // BitsPerSample = 16

    // data sub-chunk
    writeAscii(view, 36, 'data');
    view.setUint32(40, dataByteLength, true);

    var offset = 44;
    for (var i = 0; i < numSamples; i++) {
      var raw = float32Samples[i];
      var sample = Number.isFinite(raw) ? raw : 0;
      if (sample > 1) sample = 1;
      if (sample < -1) sample = -1;
      var pcm = sample < 0 ? Math.round(sample * 0x8000) : Math.round(sample * 0x7fff);
      if (pcm > 32767) pcm = 32767;
      if (pcm < -32768) pcm = -32768;
      view.setInt16(offset, pcm, true);
      offset += 2;
    }

    return new Uint8Array(buffer);
  }

  /**
   * Stack-safe, dependency-free Uint8Array -> RFC 4648 base64 encoder.
   * Safe for multi-megabyte WAV buffers on iOS Safari (never uses spread args).
   *
   * @param {Uint8Array|ArrayBuffer} input
   * @returns {string}
   */
  function bytesToBase64(input) {
    var bytes = input instanceof Uint8Array ? input : new Uint8Array(input || 0);
    if (bytes.length === 0) {
      return '';
    }
    if (typeof Buffer !== 'undefined' && typeof Buffer.from === 'function') {
      return Buffer.from(bytes.buffer, bytes.byteOffset, bytes.byteLength).toString('base64');
    }
    if (typeof btoa === 'function') {
      var chunkSize = 0x8000;
      var parts = [];
      for (var i = 0; i < bytes.length; i += chunkSize) {
        var slice = bytes.subarray(i, Math.min(i + chunkSize, bytes.length));
        var str = '';
        for (var j = 0; j < slice.length; j++) {
          str += String.fromCharCode(slice[j]);
        }
        parts.push(str);
      }
      return btoa(parts.join(''));
    }
    // Pure JS fallback when neither btoa nor Buffer exists.
    var out = [];
    for (var k = 0; k < bytes.length; k += 3) {
      var b0 = bytes[k];
      var has1 = k + 1 < bytes.length;
      var has2 = k + 2 < bytes.length;
      var b1 = has1 ? bytes[k + 1] : 0;
      var b2 = has2 ? bytes[k + 2] : 0;
      var triple = (b0 << 16) | (b1 << 8) | b2;
      out.push(
        BASE64_ALPHABET[(triple >> 18) & 0x3f],
        BASE64_ALPHABET[(triple >> 12) & 0x3f],
        has1 ? BASE64_ALPHABET[(triple >> 6) & 0x3f] : '=',
        has2 ? BASE64_ALPHABET[triple & 0x3f] : '='
      );
    }
    return out.join('');
  }

  /**
   * Build the exact JSON body accepted by POST /api/voice-note in reonic/demo_server.py.
   * Refuses unless consent === true and audioBase64 is non-empty.
   */
  function buildVoiceNotePayload(opts) {
    var o = opts || {};
    if (o.consent !== true) {
      throw makeCodedError(
        'CONSENT_REQUIRED',
        'Recording consent (consent === true) is required before sending a voice note.'
      );
    }
    var wav = o.wavResult || {};
    var b64 = String(o.audioBase64 || wav.audioBase64 || '');
    if (!b64) {
      throw makeCodedError('EMPTY_AUDIO', 'Missing base64 WAV audio payload.');
    }
    return {
      session_id: String(o.sessionId || 'live_hud'),
      consent: true,
      language: String(o.language || 'en'),
      audio_base64: b64,
    };
  }

  /**
   * Build a clean, no-login Judge QR tryout link (Demo-First Plan L49)
   * landing directly on the mobile capture screen (?view=phone&session=...).
   */
  function buildJudgeTryoutUrl(baseUrl, sessionId) {
    var rawBase = String(baseUrl || (root && root.location ? root.location.origin : '')).replace(/\/+$/, '');
    var rawSid = String(sessionId || ('judge_' + Date.now().toString(36)));
    var safeSid = rawSid.replace(/[^A-Za-z0-9_-]/g, '') || 'judge_try';
    return rawBase + '/?view=phone&session=' + encodeURIComponent(safeSid) + '&tryout=1';
  }

  /**
   * Check whether the current browser environment can record PCM WAV audio.
   * Surfaces honest HTTPS/secure-context status for public phone tryouts.
   */
  function checkBrowserSupport(env) {
    var g = env || root || {};
    var nav = g.navigator || {};
    var hasMediaDevices = Boolean(nav.mediaDevices && typeof nav.mediaDevices.getUserMedia === 'function');
    var hasAudioContext = Boolean(g.AudioContext || g.webkitAudioContext);
    var isSecure = g.isSecureContext !== false;
    var supported = hasMediaDevices && hasAudioContext && isSecure;
    var reason = supported
      ? 'ok'
      : !isSecure
      ? 'Microphone access on phones requires HTTPS (secure context).'
      : !hasMediaDevices
      ? 'Browser does not expose navigator.mediaDevices.getUserMedia.'
      : 'Browser does not support Web Audio API AudioContext.';
    return {
      supported: supported,
      hasMediaDevices: hasMediaDevices,
      hasAudioContext: hasAudioContext,
      isSecureContext: isSecure,
      reason: reason,
    };
  }

  /**
   * Create a self-contained WAV recorder instance.
   * Accepts an optional env injection (navigator, AudioContext, Blob) for deterministic tests.
   */
  function createRecorder(config) {
    var cfg = config || {};
    var env = cfg.env || root || {};
    var targetSampleRate = Number(cfg.targetSampleRate || TARGET_SAMPLE_RATE);
    var maxDurationMs = Number(cfg.maxDurationMs || DEFAULT_MAX_DURATION_MS);

    var state = {
      recording: false,
      consentGranted: false,
      inputSampleRate: targetSampleRate,
      chunks: [],
      stream: null,
      audioContext: null,
      sourceNode: null,
      processorNode: null,
      silentGainNode: null,
      maxTimer: null,
      startedAtMs: 0,
    };

    function cleanup() {
      if (state.maxTimer !== null) {
        clearTimeout(state.maxTimer);
        state.maxTimer = null;
      }
      if (state.processorNode) {
        try {
          state.processorNode.onaudioprocess = null;
        } catch (_e1) {}
        try {
          state.processorNode.disconnect();
        } catch (_e2) {}
        state.processorNode = null;
      }
      if (state.sourceNode) {
        try {
          state.sourceNode.disconnect();
        } catch (_e3) {}
        state.sourceNode = null;
      }
      if (state.silentGainNode) {
        try {
          state.silentGainNode.disconnect();
        } catch (_e4) {}
        state.silentGainNode = null;
      }
      if (state.stream) {
        try {
          var tracks = typeof state.stream.getTracks === 'function' ? state.stream.getTracks() : [];
          for (var i = 0; i < tracks.length; i++) {
            if (tracks[i] && typeof tracks[i].stop === 'function') {
              tracks[i].stop();
            }
          }
        } catch (_e5) {}
        state.stream = null;
      }
      if (state.audioContext) {
        var ctxToClose = state.audioContext;
        state.audioContext = null;
        try {
          if (ctxToClose.state !== 'closed' && typeof ctxToClose.close === 'function') {
            var closeRet = ctxToClose.close();
            if (closeRet && typeof closeRet.catch === 'function') {
              closeRet.catch(function () {});
            }
          }
        } catch (_e6) {}
      }
      state.recording = false;
    }

    function cancel() {
      cleanup();
      state.chunks = [];
      state.consentGranted = false;
    }

    async function start(options) {
      var opts = options || {};
      // STRICT CONSENT GUARD: refuse unless consent is boolean true.
      if (opts.consent !== true) {
        throw makeCodedError(
          'CONSENT_REQUIRED',
          'Recording consent must be explicitly true before accessing the microphone (photo-only mode stays active).'
        );
      }
      if (state.recording) {
        throw makeCodedError('ALREADY_RECORDING', 'Recorder is already active.');
      }

      var support = checkBrowserSupport(env);
      if (!support.supported) {
        throw makeCodedError('UNSUPPORTED_BROWSER', support.reason);
      }

      var reqTargetRate = Number(opts.targetSampleRate || targetSampleRate);
      if (!Number.isFinite(reqTargetRate) || reqTargetRate <= 0 || Math.floor(reqTargetRate) !== reqTargetRate) {
        throw new RangeError('targetSampleRate must be a positive integer');
      }
      targetSampleRate = reqTargetRate;

      var stream = null;
      try {
        stream = await env.navigator.mediaDevices.getUserMedia({
          audio: {
            channelCount: 1,
            echoCancellation: true,
            noiseSuppression: true,
            autoGainControl: true,
          },
          video: false,
        });
        state.stream = stream;

        var AudioCtx = env.AudioContext || env.webkitAudioContext;
        var ctx;
        try {
          ctx = new AudioCtx({ sampleRate: targetSampleRate });
        } catch (_ctorErr) {
          // iOS Safari may reject custom sampleRate options; fall back to native hardware rate and downsample.
          ctx = new AudioCtx();
        }
        state.audioContext = ctx;

        if (ctx.state === 'suspended' && typeof ctx.resume === 'function') {
          await ctx.resume();
        }

        state.inputSampleRate = Number(ctx.sampleRate) || targetSampleRate;
        state.chunks = [];
        state.consentGranted = true;

        var source = ctx.createMediaStreamSource(stream);
        var processor = ctx.createScriptProcessor(SCRIPT_BUFFER_SIZE, 1, 1);
        var silentGain = ctx.createGain();
        if (silentGain && silentGain.gain) {
          silentGain.gain.value = 0;
        }

        processor.onaudioprocess = function (audioEvent) {
          if (!state.recording || !state.consentGranted) {
            return;
          }
          var inBuf = audioEvent && audioEvent.inputBuffer;
          if (!inBuf || typeof inBuf.getChannelData !== 'function') {
            return;
          }
          var chCount = inBuf.numberOfChannels || 1;
          var ch0 = inBuf.getChannelData(0);
          if (!ch0 || !ch0.length) {
            return;
          }
          if (chCount <= 1) {
            state.chunks.push(new Float32Array(ch0));
          } else {
            var mono = new Float32Array(ch0.length);
            for (var c = 0; c < chCount; c++) {
              var chData = inBuf.getChannelData(c);
              for (var n = 0; n < ch0.length; n++) {
                mono[n] += chData[n] / chCount;
              }
            }
            state.chunks.push(mono);
          }
        };

        source.connect(processor);
        processor.connect(silentGain);
        if (ctx.destination) {
          silentGain.connect(ctx.destination);
        }

        state.sourceNode = source;
        state.processorNode = processor;
        state.silentGainNode = silentGain;
        state.recording = true;
        state.startedAtMs = Date.now();

        var effectiveMaxMs = Number(opts.maxDurationMs !== undefined ? opts.maxDurationMs : maxDurationMs);
        if (Number.isFinite(effectiveMaxMs) && effectiveMaxMs > 0) {
          state.maxTimer = setTimeout(function () {
            if (state.recording && typeof opts.onMaxDuration === 'function') {
              try {
                opts.onMaxDuration();
              } catch (_cbErr) {}
            } else if (state.recording) {
              stop().catch(function () {});
            }
          }, effectiveMaxMs);
        }

        return {
          recording: true,
          inputSampleRate: state.inputSampleRate,
          targetSampleRate: targetSampleRate,
        };
      } catch (err) {
        // Guarantee mic tracks and AudioContext are torn down on any startup error.
        cleanup();
        state.chunks = [];
        state.consentGranted = false;
        throw err;
      }
    }

    async function stop() {
      if (!state.recording) {
        throw makeCodedError('NOT_RECORDING', 'Recorder is not currently recording.');
      }
      var capturedChunks = state.chunks;
      var inRate = state.inputSampleRate;
      var outRate = targetSampleRate;
      var hadConsent = state.consentGranted;

      try {
        cleanup();
      } finally {
        state.chunks = [];
        state.consentGranted = false;
      }

      if (!hadConsent) {
        throw makeCodedError('CONSENT_REVOKED', 'Recording consent was revoked before stop.');
      }

      var merged = mergeFloat32Chunks(capturedChunks);
      var resampled = downsampleFloat32(merged, inRate, outRate);
      var wavBytes = encodePCM16ToWav(resampled, outRate);
      var audioBase64 = bytesToBase64(wavBytes);
      var BlobCtor = env.Blob || (typeof Blob !== 'undefined' ? Blob : null);
      var blob = BlobCtor ? new BlobCtor([wavBytes], { type: 'audio/wav' }) : null;
      var durationSec = outRate > 0 ? resampled.length / outRate : 0;

      return {
        blob: blob,
        wavBytes: wavBytes,
        audioBase64: audioBase64,
        dataUrl: 'data:audio/wav;base64,' + audioBase64,
        mimeType: 'audio/wav',
        sampleRate: outRate,
        channels: CHANNELS,
        bitsPerSample: BITS_PER_SAMPLE,
        sampleCount: resampled.length,
        byteLength: wavBytes.byteLength,
        durationSec: Number(durationSec.toFixed(3)),
      };
    }

    function isRecording() {
      return state.recording;
    }

    return {
      start: start,
      stop: stop,
      cancel: cancel,
      isRecording: isRecording,
    };
  }

  var defaultRecorder = createRecorder({ env: root });

  var api = {
    TARGET_SAMPLE_RATE: TARGET_SAMPLE_RATE,
    CHANNELS: CHANNELS,
    BITS_PER_SAMPLE: BITS_PER_SAMPLE,
    mergeFloat32Chunks: mergeFloat32Chunks,
    downsampleFloat32: downsampleFloat32,
    encodePCM16ToWav: encodePCM16ToWav,
    bytesToBase64: bytesToBase64,
    buildVoiceNotePayload: buildVoiceNotePayload,
    buildJudgeTryoutUrl: buildJudgeTryoutUrl,
    checkBrowserSupport: checkBrowserSupport,
    createRecorder: createRecorder,
    start: function (options) {
      return defaultRecorder.start(options);
    },
    stop: function () {
      return defaultRecorder.stop();
    },
    cancel: function () {
      return defaultRecorder.cancel();
    },
    isRecording: function () {
      return defaultRecorder.isRecording();
    },
  };

  if (root && typeof root === 'object') {
    root.SiteGateWavRecorder = api;
  }
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
})(typeof window !== 'undefined' ? window : globalThis);
