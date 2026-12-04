import { readFileSync } from 'fs';
import { join } from 'path';
import { NextRequest } from 'next/server';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { readFeatureFlagBoolean } from '@/lib/config/feature-flags';
import {
  VOICE_ENROLLMENT_PARAGRAPH,
  getVoiceEnrollmentPhrases,
  getVoicePreviewText,
} from '@/lib/voice-cloning/phrases';
import {
  MAX_RECORDING_DURATION_SECONDS,
  MIN_RECORDING_DURATION_SECONDS,
  VOICE_ENROLLMENT_TARGET_SECONDS,
} from '@/lib/voice-cloning/limits';
import {
  DEFAULT_CHATTERBOX_MODEL_VARIANT,
  LEGACY_CHATTERBOX_MODEL_VARIANT,
  RECOMMENDED_VOICE_GENERATION_SETTINGS,
  VOICE_SETTINGS_PRESETS,
  resolveVoiceProfileGenerationSettings,
  resolveVoiceProfileModelVariant,
  toPublicVoiceProfile,
  validateVoiceGenerationSettings,
  voiceGenerationPresetForSettings,
  TeachingVoiceProviderOperationError,
  VoiceProviderProfileNotFoundError,
  type VoiceProfile,
} from '@/lib/voice-cloning/types';
import {
  clippingMetricsFromPcmFloat32,
  decideVoiceRecordingQuality,
  evaluateVoiceRecordingQuality,
  parseTotalSilenceSeconds,
  qualityMetricsFromFfmpegReports,
  VoiceRecordingQualityError,
} from '@/lib/voice-cloning/audio-validation';

const repoRoot = process.cwd();
const nextServerMocks = vi.hoisted(() => ({
  afterCallbacks: [] as Array<() => Promise<void> | void>,
}));

vi.mock('next/server', async (importOriginal) => {
  const actual = await importOriginal<typeof import('next/server')>();
  return {
    ...actual,
    after: (callback: () => Promise<void> | void) => {
      nextServerMocks.afterCallbacks.push(callback);
    },
  };
});

describe('voice cloning feature flag', () => {
  it('defaults false for unset or non-truthy values', () => {
    expect(readFeatureFlagBoolean(undefined)).toBe(false);
    expect(readFeatureFlagBoolean('')).toBe(false);
    expect(readFeatureFlagBoolean('false')).toBe(false);
  });

  it('accepts canonical truthy values', () => {
    expect(readFeatureFlagBoolean('true')).toBe(true);
    expect(readFeatureFlagBoolean('1')).toBe(true);
    expect(readFeatureFlagBoolean('yes')).toBe(true);
    expect(readFeatureFlagBoolean('on')).toBe(true);
  });
});

describe('voice profile privacy', () => {
  it('returns an opaque public profile without private paths', () => {
    const profile: VoiceProfile = {
      id: 'vcp_test',
      ownerId: 'local-faculty',
      displayName: 'My Teaching Voice',
      provider: 'chatterbox',
      language: 'en',
      status: 'ready',
      modelVariant: 'v3',
      languageId: 'hi',
      generationSettings: VOICE_SETTINGS_PRESETS['accent-test'],
      createdAt: '2026-08-11T00:00:00.000Z',
      updatedAt: '2026-08-11T00:00:00.000Z',
      consentTimestamp: '2026-08-11T00:00:00.000Z',
      consentVersion: 'faculty-self-voice-v1',
      referenceAudioKey: '/private/reference.wav',
      providerReferenceId: 'internal-provider-id',
      profileVersion: 1,
    };

    expect(toPublicVoiceProfile(profile)).toEqual({
      id: 'vcp_test',
      displayName: 'My Teaching Voice',
      provider: 'chatterbox',
      language: 'en',
      status: 'ready',
      modelVariant: 'v3',
      languageId: 'hi',
      generationSettings: VOICE_SETTINGS_PRESETS['accent-test'],
      enhancementMode: 'standard',
      activeEngine: 'chatterbox',
      enrollmentSource: 'microphone',
      compatibleProviders: ['chatterbox'],
      qwenEnhancementMode: 'standard',
      createdAt: '2026-08-11T00:00:00.000Z',
      updatedAt: '2026-08-11T00:00:00.000Z',
      consentTimestamp: '2026-08-11T00:00:00.000Z',
      consentVersion: 'faculty-self-voice-v1',
      profileVersion: 1,
    });
  });

  it('exposes legacy V2 semantics for pre-version profiles without private paths', () => {
    const profile = toPublicVoiceProfile({
      id: 'vcp_legacy',
      ownerId: 'local-faculty',
      displayName: 'Legacy',
      provider: 'chatterbox',
      language: 'en',
      status: 'ready',
      createdAt: '2026-08-11T00:00:00.000Z',
      updatedAt: '2026-08-11T00:00:00.000Z',
      consentTimestamp: '2026-08-11T00:00:00.000Z',
      consentVersion: 'faculty-self-voice-v1',
      referenceAudioKey: '/private/reference.wav',
      providerReferenceId: 'ref-legacy',
      profileVersion: 1,
    });

    expect(profile).toMatchObject({
      id: 'vcp_legacy',
      modelVariant: LEGACY_CHATTERBOX_MODEL_VARIANT,
    });
    expect(profile).not.toHaveProperty('referenceAudioKey');
    expect(profile).not.toHaveProperty('providerReferenceId');
  });

  it('maps retained Qwen metadata to Chatterbox without exposing its stale preview', () => {
    const profile = toPublicVoiceProfile({
      id: 'vcp_qwen_legacy',
      ownerId: 'local-faculty',
      displayName: 'Legacy Teaching Voice',
      provider: 'qwen3',
      language: 'en',
      status: 'ready',
      createdAt: '2026-08-11T00:00:00.000Z',
      updatedAt: '2026-08-11T00:00:00.000Z',
      consentTimestamp: '2026-08-11T00:00:00.000Z',
      consentVersion: 'faculty-self-voice-v1',
      referenceAudioKey: '/private/reference.wav',
      providerReferenceId: 'qwen-reference',
      profileVersion: 1,
      preview: { format: 'wav', base64: 'old-qwen-preview', createdAt: '2026-08-11' },
    });

    expect(profile).toMatchObject({ provider: 'chatterbox', modelVariant: 'v3' });
    expect(profile).not.toHaveProperty('preview');
  });

  it('hides deleted profiles', () => {
    expect(
      toPublicVoiceProfile({
        id: 'vcp_deleted',
        ownerId: 'local-faculty',
        displayName: 'Deleted',
        provider: 'chatterbox',
        language: 'en',
        status: 'deleted',
        createdAt: '2026-08-11T00:00:00.000Z',
        updatedAt: '2026-08-11T00:00:00.000Z',
        consentTimestamp: '2026-08-11T00:00:00.000Z',
        consentVersion: 'faculty-self-voice-v1',
        profileVersion: 1,
      }),
    ).toBeNull();
  });
});

describe('explicit cloned voice TTS routing', () => {
  const synthesizeFacultyVoice = vi.fn();
  const generateTTS = vi.fn();
  const enqueueTeachingVoiceJob = vi.fn();
  const resolveFacultyVoiceSelection = vi.fn();

  beforeEach(async () => {
    vi.resetModules();
    synthesizeFacultyVoice.mockReset();
    generateTTS.mockReset();
    resolveFacultyVoiceSelection.mockReset().mockResolvedValue({
      providerId: 'indicf5',
      synthesisLanguage: 'hi',
    });
    enqueueTeachingVoiceJob.mockReset().mockReturnValue({
      job: {
        id: 'rq_indicf5_test_job_123456789',
        status: 'queued',
        queuePosition: 1,
        jobsAhead: 0,
        queueDepth: 1,
        estimatedWaitMs: null,
      },
      reused: false,
    });
    vi.doMock('@/lib/voice-cloning/synthesis', () => ({
      resolveFacultyVoiceSelection,
      synthesizeFacultyVoice,
    }));
    vi.doMock('@/lib/voice-cloning/teaching-voice-jobs', () => ({
      enqueueTeachingVoiceJobDurably: enqueueTeachingVoiceJob,
    }));
    vi.doMock('@/lib/audio/tts-providers', () => ({
      generateTTS,
      QwenTTSError: class QwenTTSError extends Error {},
      TTSRateLimitError: class TTSRateLimitError extends Error {},
      TTSInvalidResponseError: class TTSInvalidResponseError extends Error {},
    }));
    vi.doMock('@/lib/server/usage-storage', () => ({ recordGenerationUsage: vi.fn() }));
    vi.doMock('@/lib/server/provider-config', () => ({
      isServerConfiguredProvider: vi.fn(() => false),
      isServerTTSProviderDisabled: vi.fn(() => false),
      resolveTTSApiKey: vi.fn(() => undefined),
      resolveTTSBaseUrl: vi.fn(() => undefined),
      resolveTTSModel: vi.fn((_providerId, modelId) => modelId),
      TTSModelNotAllowedError: class TTSModelNotAllowedError extends Error {},
    }));
    vi.doMock('@/lib/server/ssrf-guard', () => ({ validateUrlForSSRF: vi.fn(() => null) }));
    vi.doMock('@/lib/auth/server', () => ({
      requireSessionUser: vi.fn(async () => ({
        id: 'usr_faculty_a',
        role: 'faculty',
        status: 'active',
      })),
    }));
  });

  function request(body: Record<string, unknown>) {
    return new Request('http://localhost/api/generate/tts', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        text: 'Hello class',
        audioId: 'audio-1',
        ttsProviderId: 'browser-native-tts',
        ttsVoice: 'default',
        ...body,
      }),
    });
  }

  it('routes explicit faculty voice requests to the clone provider before default TTS guards', async () => {
    const { POST } = await import('@/app/api/generate/tts/route');

    const response = await POST(
      request({ teacherVoiceProfileId: 'vcp_ready', language: 'hi' }) as never,
    );
    const data = await response.json();

    expect(response.status).toBe(202);
    expect(data).toMatchObject({
      success: true,
      async: true,
      audioId: 'audio-1',
      teachingVoiceProvider: 'indicf5',
      status: 'queued',
    });
    expect(enqueueTeachingVoiceJob).toHaveBeenCalledWith({
      providerId: 'indicf5',
      ownerId: 'usr_faculty_a',
      profileId: 'vcp_ready',
      text: 'Hello class',
      language: 'hi',
      audioId: 'audio-1',
      stageId: undefined,
      outlineId: undefined,
      sceneId: undefined,
    });
    expect(synthesizeFacultyVoice).not.toHaveBeenCalled();
    expect(generateTTS).not.toHaveBeenCalled();
  });

  it('does not silently fall back when Teaching Voice queue admission fails', async () => {
    enqueueTeachingVoiceJob.mockImplementation(() => {
      throw new Error('voice queue unavailable');
    });
    const { POST } = await import('@/app/api/generate/tts/route');

    const response = await POST(request({ teacherVoiceProfileId: 'vcp_ready' }) as never);
    const data = await response.json();

    expect(response.status).toBe(500);
    expect(data).toMatchObject({
      success: false,
      errorCode: 'GENERATION_FAILED',
    });
    expect(generateTTS).not.toHaveBeenCalled();
  });

  it('queues Qwen classroom narration with Qwen provider metadata', async () => {
    resolveFacultyVoiceSelection.mockResolvedValue({
      providerId: 'qwen3-tts',
      synthesisLanguage: 'en',
    });
    enqueueTeachingVoiceJob.mockReturnValue({
      job: {
        id: 'rq_qwen3_test_job_1234567890',
        status: 'queued',
        queuePosition: 1,
        jobsAhead: 0,
        queueDepth: 1,
        estimatedWaitMs: null,
      },
      reused: false,
    });
    const { POST } = await import('@/app/api/generate/tts/route');

    const response = await POST(
      request({ teacherVoiceProfileId: 'vcp_ready', language: 'en' }) as never,
    );
    const data = await response.json();

    expect(response.status).toBe(202);
    expect(data).toMatchObject({ teachingVoiceProvider: 'qwen3-tts', status: 'queued' });
    expect(enqueueTeachingVoiceJob).toHaveBeenCalledWith(
      expect.objectContaining({
        providerId: 'qwen3-tts',
        profileId: 'vcp_ready',
        text: 'Hello class',
        language: 'en',
      }),
    );
    expect(generateTTS).not.toHaveBeenCalled();
  });
});

describe('faculty voice synthesis language resolution', () => {
  const synthesize = vi.fn();
  const createProfile = vi.fn();
  const masterGeneratedVoiceAudio = vi.fn();
  const referenceAudioExists = vi.fn();
  const writeVoiceProfile = vi.fn();

  beforeEach(async () => {
    vi.resetModules();
    synthesize.mockReset();
    createProfile.mockReset();
    masterGeneratedVoiceAudio.mockReset();
    referenceAudioExists.mockReset();
    writeVoiceProfile.mockReset();
    referenceAudioExists.mockResolvedValue(true);
    writeVoiceProfile.mockResolvedValue(undefined);
    masterGeneratedVoiceAudio.mockImplementation(async (audio, _format) => ({
      audio: new Uint8Array([...audio, 8]),
      format: 'wav',
    }));
    vi.doUnmock('@/lib/voice-cloning/synthesis');
    vi.doMock('@/lib/voice-cloning/config', () => ({
      isVoiceCloningServerEnabled: () => true,
      getVoiceCloningProviderId: () => 'chatterbox',
    }));
    vi.doMock('@/lib/voice-cloning/storage', () => ({
      readVoiceProfile: vi.fn(async () => ({
        id: 'vcp_ready',
        ownerId: 'local-faculty',
        displayName: 'Faculty Voice',
        provider: 'chatterbox',
        language: 'en',
        status: 'ready',
        modelVariant: 'v3',
        languageId: 'en',
        generationSettings: VOICE_SETTINGS_PRESETS['accent-test'],
        createdAt: '2026-08-11T00:00:00.000Z',
        updatedAt: '2026-08-11T00:00:00.000Z',
        consentTimestamp: '2026-08-11T00:00:00.000Z',
        consentVersion: 'faculty-self-voice-v1',
        referenceAudioKey: '/private/reference.wav',
        providerReferenceId: 'ref-1',
        profileVersion: 1,
      })),
      referenceAudioExists,
      writeVoiceProfile,
      resolveReferenceAudioPath: (key: string) => key,
    }));
    vi.doMock('@/lib/voice-cloning/audio-validation', async () => {
      const actual = await vi.importActual<typeof import('@/lib/voice-cloning/audio-validation')>(
        '@/lib/voice-cloning/audio-validation',
      );
      return {
        ...actual,
        masterGeneratedVoiceAudio,
      };
    });
    vi.doMock('@/lib/voice-cloning/provider', () => ({
      getVoiceCloningProvider: () => ({
        createProfile,
        synthesize,
      }),
    }));
  });

  it('uses saved Chatterbox synthesis language instead of an unrelated lesson directive', async () => {
    synthesize.mockResolvedValue({ audio: new Uint8Array([1]), format: 'wav' });
    const { synthesizeFacultyVoice } = await import('@/lib/voice-cloning/synthesis');

    await expect(
      synthesizeFacultyVoice({
        profileId: 'vcp_ready',
        ownerId: 'local-faculty',
        text: 'Hello class',
        language: 'Use clear beginner-friendly wording throughout.',
      }),
    ).resolves.toMatchObject({ format: 'wav' });
    expect(synthesize).toHaveBeenCalledWith(
      expect.objectContaining({ text: 'Hello class', language: 'en' }),
    );
  });

  it('re-registers a persisted profile after provider restart and retries synthesis once', async () => {
    synthesize
      .mockRejectedValueOnce(new VoiceProviderProfileNotFoundError('voice profile not found'))
      .mockResolvedValueOnce({ audio: new Uint8Array([1]), format: 'wav' });
    createProfile.mockResolvedValue({ providerReferenceId: 'ref-1' });
    const { synthesizeFacultyVoice } = await import('@/lib/voice-cloning/synthesis');

    const result = await synthesizeFacultyVoice({
      profileId: 'vcp_ready',
      ownerId: 'local-faculty',
      text: 'Hello class',
      language: 'en-US',
    });

    expect(result).toEqual({ audio: new Uint8Array([1, 8]), format: 'wav' });
    expect(referenceAudioExists).toHaveBeenCalledWith('/private/reference.wav');
    expect(createProfile).toHaveBeenCalledTimes(1);
    expect(createProfile).toHaveBeenCalledWith({
      profileId: 'vcp_ready',
      referenceAudioKey: '/private/reference.wav',
      language: 'en',
      modelVariant: 'v3',
      generationSettings: VOICE_SETTINGS_PRESETS['accent-test'],
    });
    expect(synthesize).toHaveBeenCalledTimes(2);
    expect(masterGeneratedVoiceAudio).toHaveBeenCalledTimes(1);
    expect(synthesize).toHaveBeenNthCalledWith(1, {
      providerReferenceId: 'ref-1',
      text: 'Hello class',
      language: 'en',
      modelVariant: 'v3',
      generationSettings: VOICE_SETTINGS_PRESETS['accent-test'],
    });
    expect(synthesize).toHaveBeenNthCalledWith(2, {
      providerReferenceId: 'ref-1',
      text: 'Hello class',
      language: 'en',
      modelVariant: 'v3',
      generationSettings: VOICE_SETTINGS_PRESETS['accent-test'],
    });
  });

  it('does not re-register when the persisted private reference audio is missing', async () => {
    referenceAudioExists.mockResolvedValue(false);
    const { synthesizeFacultyVoice } = await import('@/lib/voice-cloning/synthesis');

    await expect(
      synthesizeFacultyVoice({
        profileId: 'vcp_ready',
        ownerId: 'local-faculty',
        text: 'Hello class',
        language: 'en',
      }),
    ).rejects.toThrow('Voice profile reference audio not found');

    expect(createProfile).not.toHaveBeenCalled();
    expect(synthesize).not.toHaveBeenCalled();
  });
});

describe('faculty voice model variants', () => {
  it('defaults new profiles to V3 and legacy persisted profiles to V2', () => {
    expect(DEFAULT_CHATTERBOX_MODEL_VARIANT).toBe('v3');
    expect(resolveVoiceProfileModelVariant({ modelVariant: undefined })).toBe('v2');
    expect(resolveVoiceProfileModelVariant({ modelVariant: 'v2' })).toBe('v2');
    expect(resolveVoiceProfileModelVariant({ modelVariant: 'v3' })).toBe('v3');
  });
});

describe('faculty voice generation settings', () => {
  it('validates settings and fills missing values from recommended defaults', () => {
    expect(validateVoiceGenerationSettings({ cfgWeight: 0 })).toEqual({
      ...RECOMMENDED_VOICE_GENERATION_SETTINGS,
      cfgWeight: 0,
    });
    expect(resolveVoiceProfileGenerationSettings({ generationSettings: null })).toEqual(
      RECOMMENDED_VOICE_GENERATION_SETTINGS,
    );
    expect(() => validateVoiceGenerationSettings({ cfgWeight: 2 })).toThrow(
      'Invalid voice generation setting: cfgWeight',
    );
    expect(() => validateVoiceGenerationSettings({ unexpected: 1 })).toThrow(
      'Unknown voice generation setting: unexpected',
    );
  });

  it('recognizes safe presets and treats manual changes as custom', () => {
    expect(voiceGenerationPresetForSettings(RECOMMENDED_VOICE_GENERATION_SETTINGS)).toBe('natural');
    expect(voiceGenerationPresetForSettings(VOICE_SETTINGS_PRESETS['accent-test'])).toBe(
      'accent-test',
    );
    expect(
      voiceGenerationPresetForSettings({
        ...RECOMMENDED_VOICE_GENERATION_SETTINGS,
        temperature: 1,
      }),
    ).toBe('custom');
  });
});

describe('one-paragraph voice enrollment contract', () => {
  it('uses a single natural enrollment paragraph with duration as guidance only', () => {
    expect(VOICE_ENROLLMENT_PARAGRAPH).toContain('Today we will take a simple idea');
    expect(VOICE_ENROLLMENT_PARAGRAPH.length).toBeGreaterThan(120);
    expect(VOICE_ENROLLMENT_PARAGRAPH.length).toBeLessThan(260);
    expect(VOICE_ENROLLMENT_TARGET_SECONDS).toBe(15);
    expect(MIN_RECORDING_DURATION_SECONDS).toBeLessThanOrEqual(1);
    expect(MAX_RECORDING_DURATION_SECONDS).toBeGreaterThanOrEqual(180);
  });
});

describe('faculty voice setup UI contract', () => {
  const componentSource = () =>
    readFileSync(join(repoRoot, 'components/voice-cloning/teaching-voice-card.tsx'), 'utf8');

  it('shows one faculty-facing record or upload workflow', () => {
    const source = componentSource();

    expect(source).toContain('My Teaching Voice');
    expect(source).toContain('Record Voice');
    expect(source).toContain('Upload Audio');
    expect(source).toContain('Generate Voice');
    expect(source).toContain('Ming 3.0 TTS 0.5B');
    expect(source).toContain("formData.set('workflow', 'ming-default')");
    expect(source).not.toContain('Customize Voice');
    expect(source).not.toContain('Generate Preview');
    expect(source).not.toContain('Voice Output');
    expect(source).not.toContain('Use These Settings');
    expect(source).not.toContain('VoiceComparisonPanel');
  });

  it('keeps consent and upload transcription explicit', () => {
    const source = componentSource();

    expect(source).toContain('I own this recording or have explicit permission');
    expect(source).toContain('Transcribe Audio');
    expect(source).toContain('Enter or correct the exact words spoken');
    expect(source).toContain("formData.set('referenceText', transcript.trim())");
    expect(source).not.toContain('Reference transcript (optional)');
  });

  it('prevents duplicate generation and preserves earlier profiles during replacement', () => {
    const source = componentSource();

    expect(source).toContain('requestInFlightRef.current');
    expect(source).toContain('if (!profile || requestInFlightRef.current) return');
    expect(source).toContain('if (!recording.blob || requestInFlightRef.current) return');
    expect(source).toContain('previous voices are preserved');
    expect(source).not.toContain("method: 'DELETE'");
  });
});

describe('faculty voice recording quality analysis', () => {
  const validMetrics = {
    durationSeconds: 15,
    meanVolumeDb: -24,
    maxVolumeDb: -4,
    silenceSeconds: 1.5,
    silenceRatio: 0.1,
    clippedSampleRatio: 0,
    maxConsecutiveClippingMs: 0,
    clippedSampleCount: 0,
    totalSampleCount: 360000,
  };

  it('parses deterministic FFmpeg quality reports', () => {
    expect(
      qualityMetricsFromFfmpegReports({
        durationSeconds: 15,
        volumeReport: '[Parsed_volumedetect_0] mean_volume: -23.5 dB\nmax_volume: -3.1 dB',
        silenceReport:
          'silence_start: 0\nsilence_end: 0.7 | silence_duration: 0.7\nsilence_duration: 0.4',
        clipping: {
          clippedSampleRatio: 0.001,
          maxConsecutiveClippingMs: 2,
          clippedSampleCount: 360,
          totalSampleCount: 360000,
        },
      }),
    ).toMatchObject({
      durationSeconds: 15,
      meanVolumeDb: -23.5,
      maxVolumeDb: -3.1,
      silenceSeconds: 1.1,
      silenceRatio: expect.closeTo(0.073333, 6),
      clippedSampleRatio: 0.001,
      maxConsecutiveClippingMs: 2,
    });
    expect(parseTotalSilenceSeconds('silence_duration: 2\nsilence_duration: 1.25')).toBe(3.25);
  });

  it('accepts a valid teaching-voice signal', () => {
    expect(evaluateVoiceRecordingQuality(validMetrics)).toEqual({
      severity: 'pass',
      warnings: [],
    });
  });

  it('accepts ordinary natural paragraph recordings without a narrow duration window', () => {
    expect(evaluateVoiceRecordingQuality({ ...validMetrics, durationSeconds: 15 }).severity).toBe(
      'pass',
    );
    expect(evaluateVoiceRecordingQuality({ ...validMetrics, durationSeconds: 20 }).severity).toBe(
      'pass',
    );
    expect(evaluateVoiceRecordingQuality({ ...validMetrics, durationSeconds: 45 }).severity).toBe(
      'pass',
    );
  });

  it('warns for hot audio without rejecting isolated peaks', () => {
    expect(
      decideVoiceRecordingQuality({
        ...validMetrics,
        maxVolumeDb: -0.2,
        clippedSampleRatio: 0.00001,
        maxConsecutiveClippingMs: 0.2,
        clippedSampleCount: 4,
      }),
    ).toMatchObject({
      severity: 'warning',
      warnings: ['The recording is a little loud, but still usable.'],
    });
  });

  it('rejects sustained clipping using clipped sample ratio and consecutive clipping duration', () => {
    expect(() =>
      evaluateVoiceRecordingQuality({
        ...validMetrics,
        maxVolumeDb: -0.1,
        clippedSampleRatio: 0.02,
        maxConsecutiveClippingMs: 5,
        clippedSampleCount: 7200,
      }),
    ).toThrow('sustained distortion');
    expect(() =>
      evaluateVoiceRecordingQuality({
        ...validMetrics,
        clippedSampleRatio: 0.001,
        maxConsecutiveClippingMs: 30,
      }),
    ).toThrow('sustained distortion');
  });

  it('computes clipped sample ratio and longest clipped run from decoded PCM', () => {
    const pcm = Buffer.alloc(8 * 4);
    [0, 0.25, 0.999, 1, -1, 0, -0.999, 0.1].forEach((sample, index) => {
      pcm.writeFloatLE(sample, index * 4);
    });

    expect(clippingMetricsFromPcmFloat32(pcm, 1000)).toEqual({
      clippedSampleRatio: 0.5,
      maxConsecutiveClippingMs: 3,
      clippedSampleCount: 4,
      totalSampleCount: 8,
    });
  });

  it('rejects near-empty, quiet, silent, clipped, and invalid audio', () => {
    expect(() => evaluateVoiceRecordingQuality({ ...validMetrics, durationSeconds: 0.2 })).toThrow(
      VoiceRecordingQualityError,
    );
    expect(() => evaluateVoiceRecordingQuality({ ...validMetrics, meanVolumeDb: -54 })).toThrow(
      'The recording is too quiet',
    );
    expect(() =>
      evaluateVoiceRecordingQuality({ ...validMetrics, silenceSeconds: 7, silenceRatio: 0.7 }),
    ).toThrow('too much silence');
    expect(() =>
      qualityMetricsFromFfmpegReports({
        durationSeconds: 15,
        volumeReport: 'no volume here',
        silenceReport: '',
      }),
    ).toThrow('could not be analyzed');
  });
});

describe('voice profile model preview API', () => {
  const createProfile = vi.fn();
  const deleteProfile = vi.fn();
  const generatePreview = vi.fn();
  const writeVoiceProfile = vi.fn();
  const readVoiceProfile = vi.fn();
  const findCurrentVoiceProfile = vi.fn();
  const findVoiceProfileByEnrollmentAttempt = vi.fn();
  const listVoiceProfiles = vi.fn();
  const deleteVoiceProfileAssets = vi.fn();
  const writeReferenceAudio = vi.fn();
  const writeOriginalRecording = vi.fn();
  const referenceAudioExists = vi.fn();
  const normalizeVoiceEnrollmentRecording = vi.fn();
  const masterGeneratedVoiceAudio = vi.fn();
  const processChatterboxAudioVariants = vi.fn();
  const isVoiceEnhancementAllowed = vi.fn();
  const isQwen3TtsPreviewEnabled = vi.fn();
  const isQwen3TtsClassroomEnabled = vi.fn();
  const generateQwen3TtsModelPreview = vi.fn();
  const currentQwen3TtsPreview = vi.fn();
  const activateEnhancedQwenTeachingVoice = vi.fn();
  const activateMing3TeachingVoice = vi.fn();
  const createVoiceProfileId = vi.fn(() => 'vcp_new');

  beforeEach(async () => {
    vi.resetModules();
    createProfile.mockReset();
    deleteProfile.mockReset();
    generatePreview.mockReset();
    writeVoiceProfile.mockReset();
    readVoiceProfile.mockReset();
    findCurrentVoiceProfile.mockReset();
    findVoiceProfileByEnrollmentAttempt.mockReset();
    listVoiceProfiles.mockReset();
    deleteVoiceProfileAssets.mockReset();
    writeReferenceAudio.mockReset();
    writeOriginalRecording.mockReset();
    referenceAudioExists.mockReset();
    normalizeVoiceEnrollmentRecording.mockReset();
    masterGeneratedVoiceAudio.mockReset();
    processChatterboxAudioVariants.mockReset();
    isVoiceEnhancementAllowed.mockReset();
    isQwen3TtsPreviewEnabled.mockReset();
    isQwen3TtsClassroomEnabled.mockReset();
    generateQwen3TtsModelPreview.mockReset();
    currentQwen3TtsPreview.mockReset();
    activateEnhancedQwenTeachingVoice.mockReset();
    activateMing3TeachingVoice.mockReset();
    createVoiceProfileId.mockClear();
    referenceAudioExists.mockResolvedValue(true);
    createProfile.mockImplementation(async ({ profileId }) => ({ providerReferenceId: profileId }));
    deleteProfile.mockResolvedValue(undefined);
    generatePreview.mockResolvedValue({ audio: new Uint8Array([1, 2]), format: 'wav' });
    writeVoiceProfile.mockResolvedValue(undefined);
    findCurrentVoiceProfile.mockResolvedValue(null);
    findVoiceProfileByEnrollmentAttempt.mockResolvedValue(null);
    listVoiceProfiles.mockResolvedValue([]);
    writeReferenceAudio.mockResolvedValue('/private/reference.wav');
    writeOriginalRecording.mockResolvedValue({
      key: '/private/original-recording.webm',
      mimeType: 'audio/webm',
      byteLength: 4,
      createdAt: '2026-10-26T00:00:00.000Z',
    });
    normalizeVoiceEnrollmentRecording.mockResolvedValue({
      referenceAudio: new Uint8Array([9, 9]),
      durationSeconds: 15,
      quality: {
        durationSeconds: 15,
        meanVolumeDb: -24,
        maxVolumeDb: -4,
        silenceSeconds: 1,
        silenceRatio: 0.067,
        clippedSampleRatio: 0,
        maxConsecutiveClippingMs: 0,
        clippedSampleCount: 0,
        totalSampleCount: 360000,
      },
      qualityDecision: { severity: 'pass', warnings: [] },
      format: 'wav',
    });
    masterGeneratedVoiceAudio.mockImplementation(async (audio, _format) => ({
      audio: new Uint8Array([...audio, 9]),
      format: 'wav',
    }));
    processChatterboxAudioVariants.mockImplementation(async (preview) => ({
      original: await masterGeneratedVoiceAudio(
        preview.audio,
        preview.format,
        'chatterbox-clarity',
      ),
    }));
    isVoiceEnhancementAllowed.mockReturnValue(false);
    isQwen3TtsPreviewEnabled.mockReturnValue(false);
    isQwen3TtsClassroomEnabled.mockReturnValue(false);
    currentQwen3TtsPreview.mockImplementation((profile) => profile.qwenPreviewCache?.result);
    activateEnhancedQwenTeachingVoice.mockImplementation(async (profile) => ({
      ...profile,
      status: 'ready',
      activeEngine: 'qwen3-tts',
      qwenEnhancementMode: 'resemble-enhance',
    }));
    activateMing3TeachingVoice.mockImplementation(async (profile) => ({
      ...profile,
      status: 'ready',
      activeEngine: 'ming3-tts',
      preview: { format: 'wav', base64: 'bWluZw==', createdAt: '2026-11-17T00:00:00.000Z' },
    }));
    vi.doMock('@/lib/server/teaching-voice-readiness', () => ({
      isLocalVoiceServiceReady: async () => true,
      isVoiceEnhancementWorkerConfigured: async () => true,
    }));
    vi.doMock('@/lib/voice-cloning/config', () => ({
      getVoiceCloningDefaultLanguage: () => 'en',
      getChatterboxDefaultModelVariant: () => 'v3',
      isVoiceCloningServerEnabled: () => true,
      isVoiceEnhancementAllowed,
      isQwen3TtsPreviewEnabled,
      isQwen3TtsClassroomEnabled,
      isMing3TtsPreviewEnabled: () => true,
    }));
    vi.doMock('@/lib/voice-cloning/audio-enhancement', () => ({
      processChatterboxAudioVariants,
    }));
    vi.doMock('@/lib/server/qwen3-tts-preview', () => ({
      createQwen3TtsPreviewCacheKey: vi.fn(() => 'qwen-cache-v1'),
      currentQwen3TtsPreview,
      generateQwen3TtsModelPreview,
      activateEnhancedQwenTeachingVoice,
    }));
    vi.doMock('@/lib/server/ming3-tts', () => ({
      activateMing3TeachingVoice,
    }));
    vi.doMock('@/lib/voice-cloning/audio-validation', () => ({
      isVoiceRecordingQualityError: (error: unknown) =>
        error instanceof VoiceRecordingQualityError ||
        (typeof error === 'object' &&
          error !== null &&
          (error as { name?: string }).name === 'VoiceRecordingQualityError'),
      masterGeneratedVoiceAudio,
      normalizeVoiceEnrollmentRecording,
    }));
    vi.doMock('@/lib/voice-cloning/storage', () => ({
      createVoiceProfileId,
      deleteVoiceProfileAssets,
      findCurrentVoiceProfile,
      findVoiceProfileByEnrollmentAttempt,
      listVoiceProfiles,
      readVoiceProfile,
      referenceAudioExists,
      writeReferenceAudio,
      writeOriginalRecording,
      writeVoiceProfile,
      resolveReferenceAudioPath: (key: string) => key,
    }));
    vi.doMock('@/lib/voice-cloning/provider', () => ({
      getVoiceCloningProvider: () => ({
        createProfile,
        generatePreview,
        deleteProfile,
      }),
    }));
    vi.doMock('@/lib/auth/server', () => ({
      markVoiceConfigured: vi.fn(),
      requireSessionUser: vi.fn(async () => ({
        id: 'local-faculty',
        role: 'faculty',
        status: 'active',
      })),
    }));
    const { clearVoiceEnrollmentJobsForTests } = await import('@/lib/server/voice-enrollment-jobs');
    clearVoiceEnrollmentJobsForTests();
    nextServerMocks.afterCallbacks.length = 0;
  });

  function readyProfile(modelVariant: 'v2' | 'v3' = 'v2'): VoiceProfile {
    return {
      id: 'vcp_ready',
      ownerId: 'local-faculty',
      displayName: 'Faculty Voice',
      provider: 'chatterbox',
      language: 'en',
      status: 'ready',
      modelVariant,
      languageId: 'en',
      generationSettings: RECOMMENDED_VOICE_GENERATION_SETTINGS,
      createdAt: '2026-08-11T00:00:00.000Z',
      updatedAt: '2026-08-11T00:00:00.000Z',
      consentTimestamp: '2026-08-11T00:00:00.000Z',
      consentVersion: 'faculty-self-voice-v1',
      referenceAudioKey: '/private/reference.wav',
      referenceText: VOICE_ENROLLMENT_PARAGRAPH,
      providerReferenceId: 'vcp_ready',
      profileVersion: 1,
      preview: { format: 'wav', base64: 'old', createdAt: '2026-08-11T00:00:00.000Z' },
    };
  }

  function enrollmentForm(): FormData {
    const data = new FormData();
    data.set('attemptId', 'attempt-voice-test');
    data.set('consent', 'true');
    data.set('languageId', 'en');
    data.set('phraseId', 'teaching-paragraph');
    data.set('referenceText', VOICE_ENROLLMENT_PARAGRAPH);
    return data;
  }

  async function runScheduledEnrollment() {
    expect(nextServerMocks.afterCallbacks).toHaveLength(1);
    await nextServerMocks.afterCallbacks[0]();
  }

  async function completedEnrollmentProfile(attemptId = 'attempt-voice-test') {
    const { GET } = await import('@/app/api/voice-cloning/enrollment/[attemptId]/route');
    const response = await GET(
      new Request(`http://localhost/api/voice-cloning/enrollment/${attemptId}`) as never,
      {
        params: Promise.resolve({ attemptId }),
      },
    );
    return response.json();
  }

  function createDeferred<T>() {
    let resolve!: (value: T) => void;
    let reject!: (error: unknown) => void;
    const promise = new Promise<T>((res, rej) => {
      resolve = res;
      reject = rej;
    });
    return { promise, resolve, reject };
  }

  it('creates new English profiles with Chatterbox and the exact approved transcript', async () => {
    const { POST } = await import('@/app/api/voice-cloning/profile/route');
    const formData = enrollmentForm();
    formData.set(
      'recording',
      new File([new Uint8Array([1, 2, 3, 4])], 'voice.webm', { type: 'audio/webm' }),
    );

    const response = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: formData,
      }) as never,
    );
    const data = await response.json();

    expect(response.status).toBe(202);
    expect(data).toMatchObject({
      success: true,
      attemptId: 'attempt-voice-test',
      status: 'queued',
    });
    expect(createProfile).not.toHaveBeenCalled();

    await runScheduledEnrollment();
    const completed = await completedEnrollmentProfile();
    expect(completed).toMatchObject({
      success: true,
      attemptId: 'attempt-voice-test',
      status: 'completed',
    });
    expect(createVoiceProfileId).toHaveBeenCalledTimes(1);
    expect(normalizeVoiceEnrollmentRecording).toHaveBeenCalledTimes(1);
    expect(normalizeVoiceEnrollmentRecording).toHaveBeenCalledWith(
      expect.objectContaining({
        mimeType: 'audio/webm',
        fileName: 'voice.webm',
      }),
    );
    expect(completed.profile.provider).toBe('chatterbox');
    expect(completed.profile.modelVariant).toBe('v3');
    expect(completed.profile.languageId).toBe('en');
    expect(completed.profile.generationSettings).toEqual(RECOMMENDED_VOICE_GENERATION_SETTINGS);
    expect(completed.profile.referenceText).toBeUndefined();
    expect(writeVoiceProfile).toHaveBeenCalledWith(
      expect.objectContaining({
        provider: 'chatterbox',
        referenceText: VOICE_ENROLLMENT_PARAGRAPH,
      }),
    );
    expect(findCurrentVoiceProfile).not.toHaveBeenCalled();
    expect(completed.profile.draftPreview.config).toEqual({
      languageId: 'en',
      modelVariant: 'v3',
      generationSettings: RECOMMENDED_VOICE_GENERATION_SETTINGS,
      enhancementMode: 'standard',
    });
    expect(completed.profile.draftPreview.preview.base64).toBe(
      Buffer.from([1, 2, 9]).toString('base64'),
    );
    expect(writeReferenceAudio).toHaveBeenCalledWith(
      'vcp_new',
      'local-faculty',
      new Uint8Array([9, 9]),
    );
    expect(writeOriginalRecording).toHaveBeenCalledWith(
      'vcp_new',
      'local-faculty',
      expect.objectContaining({
        bytes: new Uint8Array([1, 2, 3, 4]),
        mimeType: 'audio/webm',
        fileName: 'voice.webm',
      }),
    );
    expect(createProfile).toHaveBeenCalledWith(
      expect.objectContaining({
        profileId: 'vcp_new',
        language: 'en',
        referenceAudioKey: '/private/reference.wav',
        referenceText: VOICE_ENROLLMENT_PARAGRAPH,
      }),
    );
    expect(generatePreview).toHaveBeenCalledWith(
      expect.objectContaining({
        language: 'en',
      }),
    );
    expect(masterGeneratedVoiceAudio).toHaveBeenCalledWith(
      new Uint8Array([1, 2]),
      'wav',
      'chatterbox-clarity',
    );
    expect(
      writeVoiceProfile.mock.calls.filter(([profile]) => profile.status === 'preview-ready'),
    ).toHaveLength(1);
    expect(writeVoiceProfile).toHaveBeenLastCalledWith(
      expect.objectContaining({
        id: 'vcp_new',
        provider: 'chatterbox',
        languageId: 'en',
        enrollmentAttemptId: 'attempt-voice-test',
        referenceText: VOICE_ENROLLMENT_PARAGRAPH,
        providerReferenceId: 'vcp_new',
        status: 'preview-ready',
      }),
    );
  });

  it('runs the simplified workflow through enhanced Qwen without a Chatterbox preview', async () => {
    const { POST } = await import('@/app/api/voice-cloning/profile/route');
    const exactBytes = new Uint8Array([7, 7, 3, 1]);
    const form = enrollmentForm();
    form.set('attemptId', 'attempt-enhanced-qwen');
    form.set('workflow', 'enhanced-qwen');
    form.set('enrollmentSource', 'audio-import');
    form.set('recording', new File([exactBytes], 'faculty.wav', { type: 'audio/wav' }));

    const response = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: form,
      }) as never,
    );
    expect(response.status).toBe(202);
    await runScheduledEnrollment();
    const completed = await completedEnrollmentProfile('attempt-enhanced-qwen');

    expect(completed).toMatchObject({
      success: true,
      status: 'completed',
      profile: {
        activeEngine: 'qwen3-tts',
        qwenEnhancementMode: 'resemble-enhance',
        status: 'ready',
      },
    });
    expect(writeOriginalRecording).toHaveBeenCalledWith(
      'vcp_new',
      'local-faculty',
      expect.objectContaining({ bytes: exactBytes, fileName: 'faculty.wav' }),
    );
    expect(activateEnhancedQwenTeachingVoice).toHaveBeenCalledWith(
      expect.objectContaining({
        referenceText: VOICE_ENROLLMENT_PARAGRAPH,
        referenceAudioKey: '/private/reference.wav',
      }),
      'local-faculty',
    );
    expect(createProfile).not.toHaveBeenCalled();
    expect(generatePreview).not.toHaveBeenCalled();
  });

  it('runs the default simplified workflow through Ming without a Chatterbox or Qwen preview', async () => {
    const { POST } = await import('@/app/api/voice-cloning/profile/route');
    const exactBytes = new Uint8Array([5, 4, 3, 2]);
    const form = enrollmentForm();
    form.set('attemptId', 'attempt-ming-default');
    form.set('workflow', 'ming-default');
    form.set('enrollmentSource', 'audio-import');
    form.set('recording', new File([exactBytes], 'faculty.wav', { type: 'audio/wav' }));

    const response = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: form,
      }) as never,
    );
    expect(response.status).toBe(202);
    await runScheduledEnrollment();
    const completed = await completedEnrollmentProfile('attempt-ming-default');

    expect(completed).toMatchObject({
      success: true,
      status: 'completed',
      profile: { activeEngine: 'ming3-tts', status: 'ready' },
    });
    expect(activateMing3TeachingVoice).toHaveBeenCalledWith(
      expect.objectContaining({
        referenceText: VOICE_ENROLLMENT_PARAGRAPH,
        referenceAudioKey: '/private/reference.wav',
      }),
      'local-faculty',
      { allowPreReadyProfile: true },
    );
    expect(writeOriginalRecording).toHaveBeenCalledWith(
      'vcp_new',
      'local-faculty',
      expect.objectContaining({ bytes: exactBytes, fileName: 'faculty.wav' }),
    );
    expect(createProfile).not.toHaveBeenCalled();
    expect(generatePreview).not.toHaveBeenCalled();
    expect(activateEnhancedQwenTeachingVoice).not.toHaveBeenCalled();
  });

  it('requires an accurate transcript for enhanced uploaded enrollment', async () => {
    const { POST } = await import('@/app/api/voice-cloning/profile/route');
    const form = new FormData();
    form.set('attemptId', 'attempt-enhanced-without-transcript');
    form.set('workflow', 'enhanced-qwen');
    form.set('consent', 'true');
    form.set('enrollmentSource', 'audio-import');
    form.set('languageId', 'en');
    form.set('recording', new File([new Uint8Array([1, 2])], 'voice.wav', { type: 'audio/wav' }));

    const response = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: form,
      }) as never,
    );

    expect(response.status).toBe(400);
    await expect(response.json()).resolves.toMatchObject({
      success: false,
      error: expect.stringContaining('accurate transcript'),
    });
    expect(nextServerMocks.afterCallbacks).toHaveLength(0);
  });

  it('imports authorized audio with its exact transcript and preserves the original bytes', async () => {
    const { POST } = await import('@/app/api/voice-cloning/profile/route');
    const exactBytes = new Uint8Array([8, 6, 7, 5, 3, 0, 9]);
    const form = new FormData();
    form.set('attemptId', 'attempt-import-test');
    form.set('consent', 'true');
    form.set('enrollmentSource', 'audio-import');
    form.set('displayName', 'Previous seminar voice');
    form.set('languageId', 'en');
    form.set('referenceText', 'This is the exact sentence spoken in the imported recording.');
    form.set('recording', new File([exactBytes], 'seminar.wav', { type: 'audio/wav' }));

    const response = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: form,
      }) as never,
    );
    expect(response.status).toBe(202);
    await runScheduledEnrollment();
    const completed = await completedEnrollmentProfile('attempt-import-test');

    expect(completed.profile).toMatchObject({
      displayName: 'Previous seminar voice',
      enrollmentSource: 'audio-import',
    });
    expect(writeOriginalRecording).toHaveBeenCalledWith(
      'vcp_new',
      'local-faculty',
      expect.objectContaining({
        bytes: exactBytes,
        mimeType: 'audio/wav',
        fileName: 'seminar.wav',
      }),
    );
    expect(normalizeVoiceEnrollmentRecording).toHaveBeenCalledWith(
      expect.objectContaining({ bytes: exactBytes, fileName: 'seminar.wav' }),
      'provider-compatible',
    );
    expect(writeVoiceProfile).toHaveBeenCalledWith(
      expect.objectContaining({
        enrollmentSource: 'audio-import',
        referenceText: 'This is the exact sentence spoken in the imported recording.',
      }),
    );
    expect(createProfile).toHaveBeenCalledTimes(1);
  });

  it('requires import authorization but permits providers that do not need a transcript', async () => {
    const { POST } = await import('@/app/api/voice-cloning/profile/route');
    const form = new FormData();
    form.set('attemptId', 'attempt-import-rejected');
    form.set('enrollmentSource', 'audio-import');
    form.set('languageId', 'en');
    form.set('recording', new File([new Uint8Array([1, 2])], 'voice.wav', { type: 'audio/wav' }));

    const noConsent = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: form,
      }) as never,
    );
    expect(noConsent.status).toBe(400);
    form.set('consent', 'true');
    const noTranscript = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: form,
      }) as never,
    );
    expect(noTranscript.status).toBe(202);
    expect(nextServerMocks.afterCallbacks).toHaveLength(1);
    await runScheduledEnrollment();
    const completed = await completedEnrollmentProfile('attempt-import-rejected');
    expect(completed.profile.referenceText).toBeUndefined();
    expect(createProfile).toHaveBeenCalledWith(
      expect.objectContaining({ referenceText: undefined }),
    );
  });

  it('explains the transcript requirement before scheduling an IndicF5 import', async () => {
    const { POST } = await import('@/app/api/voice-cloning/profile/route');
    const form = new FormData();
    form.set('attemptId', 'attempt-indic-import');
    form.set('enrollmentSource', 'audio-import');
    form.set('languageId', 'hi');
    form.set('consent', 'true');
    form.set('recording', new File([new Uint8Array([1, 2])], 'voice.wav', { type: 'audio/wav' }));

    const response = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: form,
      }) as never,
    );
    expect(response.status).toBe(400);
    await expect(response.json()).resolves.toMatchObject({
      error: expect.stringContaining('IndicF5 requires the exact words'),
    });
    expect(nextServerMocks.afterCallbacks).toHaveLength(0);
  });

  it('rejects an enrollment transcript that differs from the displayed approved phrase', async () => {
    const { POST } = await import('@/app/api/voice-cloning/profile/route');
    const formData = enrollmentForm();
    formData.set('referenceText', 'An unrelated recording transcript');

    const response = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: formData,
      }) as never,
    );
    const data = await response.json();

    expect(response.status).toBe(400);
    expect(data).toMatchObject({ success: false, errorCode: 'INVALID_REQUEST' });
    expect(createProfile).not.toHaveBeenCalled();
  });

  it.each(['hi', 'mr'])(
    'enrolls %s with its approved transcript and Indic preview',
    async (language) => {
      const { POST } = await import('@/app/api/voice-cloning/profile/route');
      const form = enrollmentForm();
      const phrase = getVoiceEnrollmentPhrases(language)[0];
      form.set('attemptId', `attempt-${language}-voice-test`);
      form.set('languageId', language);
      form.set('phraseId', phrase.id);
      form.set('referenceText', phrase.text);
      form.set(
        'recording',
        new File([new Uint8Array([1, 2])], 'voice.webm', { type: 'audio/webm' }),
      );
      const response = await POST(
        new Request('http://localhost/api/voice-cloning/profile', {
          method: 'POST',
          body: form,
        }) as never,
      );
      expect(response.status).toBe(202);
      await runScheduledEnrollment();
      const completed = await completedEnrollmentProfile(`attempt-${language}-voice-test`);
      expect(completed).toMatchObject({
        success: true,
        status: 'completed',
        profile: { provider: 'indicf5', languageId: language },
      });
      expect(normalizeVoiceEnrollmentRecording).toHaveBeenCalledWith(
        expect.objectContaining({ mimeType: 'audio/webm', fileName: 'voice.webm' }),
        'indicf5-natural',
      );
      expect(writeVoiceProfile).toHaveBeenCalledWith(
        expect.objectContaining({
          provider: 'indicf5',
          languageId: language,
          referenceText: phrase.text,
        }),
      );
      expect(findCurrentVoiceProfile).not.toHaveBeenCalled();
      expect(generatePreview).toHaveBeenCalledWith(
        expect.objectContaining({
          language,
          text: getVoicePreviewText(language, 'indicf5'),
        }),
      );
      expect(masterGeneratedVoiceAudio).toHaveBeenCalledWith(
        new Uint8Array([1, 2]),
        'wav',
        'indicf5-natural',
      );
    },
  );

  it('activates enhanced Qwen for an owned existing profile without replacing its recording', async () => {
    const existing = readyProfile('v3');
    readVoiceProfile.mockResolvedValue(existing);
    const { PATCH } = await import('@/app/api/voice-cloning/profile/route');

    const response = await PATCH(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'PATCH',
        body: JSON.stringify({
          profileId: existing.id,
          action: 'activate-enhanced-qwen',
        }),
      }) as never,
    );

    expect(response.status).toBe(200);
    await expect(response.json()).resolves.toMatchObject({
      success: true,
      profile: {
        id: existing.id,
        activeEngine: 'qwen3-tts',
        qwenEnhancementMode: 'resemble-enhance',
      },
    });
    expect(activateEnhancedQwenTeachingVoice).toHaveBeenCalledExactlyOnceWith(
      existing,
      'local-faculty',
    );
    expect(deleteVoiceProfileAssets).not.toHaveBeenCalled();
    expect(writeReferenceAudio).not.toHaveBeenCalled();
  });

  it('activates Ming for an owned existing profile without replacing its recording', async () => {
    const existing = readyProfile('v3');
    readVoiceProfile.mockResolvedValue(existing);
    const { PATCH } = await import('@/app/api/voice-cloning/profile/route');

    const response = await PATCH(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'PATCH',
        body: JSON.stringify({ profileId: existing.id, action: 'activate-ming' }),
      }) as never,
    );

    expect(response.status).toBe(200);
    await expect(response.json()).resolves.toMatchObject({
      success: true,
      profile: { id: existing.id, activeEngine: 'ming3-tts' },
    });
    expect(activateMing3TeachingVoice).toHaveBeenCalledExactlyOnceWith(existing, 'local-faculty', {
      allowPreReadyProfile: false,
    });
    expect(deleteVoiceProfileAssets).not.toHaveBeenCalled();
    expect(writeReferenceAudio).not.toHaveBeenCalled();
  });

  it('previews English and Hindi text with Hindi synthesis from one English reference', async () => {
    readVoiceProfile.mockResolvedValue(readyProfile('v3'));
    const { PATCH } = await import('@/app/api/voice-cloning/profile/route');
    const englishPreview = await PATCH(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'PATCH',
        body: JSON.stringify({
          profileId: 'vcp_ready',
          action: 'preview-model',
          languageId: 'hi',
          previewTextLanguageId: 'en',
        }),
      }) as never,
    );
    const hindiPreview = await PATCH(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'PATCH',
        body: JSON.stringify({
          profileId: 'vcp_ready',
          action: 'preview-model',
          languageId: 'hi',
          previewTextLanguageId: 'hi',
        }),
      }) as never,
    );

    expect(englishPreview.status).toBe(200);
    expect(hindiPreview.status).toBe(200);
    expect(createProfile).toHaveBeenCalledWith(
      expect.objectContaining({ language: 'en', referenceAudioKey: '/private/reference.wav' }),
    );
    expect(generatePreview).toHaveBeenNthCalledWith(
      1,
      expect.objectContaining({ language: 'hi', text: getVoicePreviewText('en', 'chatterbox') }),
    );
    expect(generatePreview).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({ language: 'hi', text: getVoicePreviewText('hi', 'chatterbox') }),
    );
    expect(writeVoiceProfile).toHaveBeenLastCalledWith(
      expect.objectContaining({
        language: 'en',
        draftPreview: expect.objectContaining({
          config: expect.objectContaining({ languageId: 'hi', previewTextLanguageId: 'hi' }),
        }),
      }),
    );
  });

  it('rejects lesson instructions in the profile language query', async () => {
    const { GET } = await import('@/app/api/voice-cloning/profile/route');
    const response = await GET(
      new NextRequest(
        'http://localhost/api/voice-cloning/profile?language=Deliver+the+entire+course+in+Hindi',
      ),
    );

    expect(response.status).toBe(400);
    expect(findCurrentVoiceProfile).not.toHaveBeenCalled();
  });

  it.each(['hi', 'mr'] as const)(
    'resolves an existing %s IndicF5 profile from a normalized preview lookup',
    async (language) => {
      readVoiceProfile.mockResolvedValue({
        ...readyProfile(),
        provider: 'indicf5',
        language,
        languageId: language,
        referenceText: getVoiceEnrollmentPhrases(language)[0].text,
      });
      const { GET } = await import('@/app/api/voice-cloning/profile/route');
      const response = await GET(
        new NextRequest(
          `http://localhost/api/voice-cloning/profile?profileId=vcp_ready&language=${language}`,
        ),
      );

      expect(response.status).toBe(200);
      await expect(response.json()).resolves.toMatchObject({
        success: true,
        profile: { id: 'vcp_ready', provider: 'indicf5', language },
      });
      expect(readVoiceProfile).toHaveBeenCalledWith('vcp_ready', 'local-faculty');
      expect(findCurrentVoiceProfile).not.toHaveBeenCalled();
    },
  );

  it('returns the owner saved library and renames one profile without changing its creation time', async () => {
    const newest = {
      ...readyProfile('v3'),
      id: 'vcp_newest',
      displayName: 'Newest voice',
      createdAt: '2026-08-20T00:00:00.000Z',
    };
    const previous = {
      ...readyProfile('v3'),
      id: 'vcp_previous',
      displayName: 'Previous voice',
      createdAt: '2026-08-10T00:00:00.000Z',
    };
    listVoiceProfiles.mockResolvedValue([newest, previous]);
    findCurrentVoiceProfile.mockResolvedValue(newest);
    const { GET, PATCH } = await import('@/app/api/voice-cloning/profile/route');

    const libraryResponse = await GET(
      new NextRequest('http://localhost/api/voice-cloning/profile?library=true'),
    );
    await expect(libraryResponse.json()).resolves.toMatchObject({
      profiles: [
        { id: 'vcp_newest', displayName: 'Newest voice' },
        { id: 'vcp_previous', displayName: 'Previous voice' },
      ],
    });
    expect(listVoiceProfiles).toHaveBeenCalledWith('local-faculty', { readyOnly: true });

    readVoiceProfile.mockResolvedValue(previous);
    const renamed = await PATCH(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'PATCH',
        body: JSON.stringify({
          profileId: 'vcp_previous',
          action: 'rename',
          displayName: 'Earlier lecture voice',
        }),
      }) as never,
    );
    await expect(renamed.json()).resolves.toMatchObject({
      profile: {
        id: 'vcp_previous',
        displayName: 'Earlier lecture voice',
        createdAt: '2026-08-10T00:00:00.000Z',
      },
    });
    expect(readVoiceProfile).toHaveBeenCalledWith('vcp_previous', 'local-faculty');
    expect(writeVoiceProfile).toHaveBeenCalledWith(
      expect.objectContaining({
        id: 'vcp_previous',
        displayName: 'Earlier lecture voice',
        createdAt: '2026-08-10T00:00:00.000Z',
      }),
    );
  });

  it('does not rename a profile that is absent from the authenticated owner scope', async () => {
    readVoiceProfile.mockResolvedValue(null);
    const { PATCH } = await import('@/app/api/voice-cloning/profile/route');
    const response = await PATCH(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'PATCH',
        body: JSON.stringify({
          profileId: 'vcp_other_owner',
          action: 'rename',
          displayName: 'Not allowed',
        }),
      }) as never,
    );
    expect(response.status).toBe(404);
    expect(writeVoiceProfile).not.toHaveBeenCalled();
  });

  it('persists an original-versus-enhanced preview from one Chatterbox synthesis', async () => {
    readVoiceProfile.mockResolvedValue(readyProfile('v3'));
    isVoiceEnhancementAllowed.mockReturnValue(true);
    processChatterboxAudioVariants.mockResolvedValue({
      original: { audio: new Uint8Array([3, 3]), format: 'wav' },
      enhanced: { audio: new Uint8Array([8, 8]), format: 'wav' },
    });
    const { PATCH } = await import('@/app/api/voice-cloning/profile/route');

    const previewResponse = await PATCH(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'PATCH',
        body: JSON.stringify({
          profileId: 'vcp_ready',
          action: 'preview-model',
          enhancementMode: 'resemble-enhance',
        }),
      }) as never,
    );

    expect(previewResponse.status).toBe(200);
    expect(generatePreview).toHaveBeenCalledTimes(1);
    expect(processChatterboxAudioVariants).toHaveBeenCalledWith(
      expect.objectContaining({ audio: new Uint8Array([1, 2]) }),
      expect.objectContaining({ attemptEnhancement: true, languageId: 'en' }),
    );
    const draftProfile = writeVoiceProfile.mock.calls.at(-1)?.[0] as VoiceProfile;
    expect(draftProfile.draftPreview).toMatchObject({
      config: { enhancementMode: 'resemble-enhance' },
      preview: { base64: Buffer.from([8, 8]).toString('base64') },
      comparison: {
        original: { base64: Buffer.from([3, 3]).toString('base64') },
        enhanced: { base64: Buffer.from([8, 8]).toString('base64') },
      },
    });

    readVoiceProfile.mockResolvedValue(draftProfile);
    const acceptResponse = await PATCH(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'PATCH',
        body: JSON.stringify({
          profileId: 'vcp_ready',
          action: 'accept-preview',
          enhancementMode: 'resemble-enhance',
        }),
      }) as never,
    );

    expect(acceptResponse.status).toBe(200);
    await expect(acceptResponse.json()).resolves.toMatchObject({
      profile: {
        enhancementMode: 'resemble-enhance',
        preview: { base64: Buffer.from([8, 8]).toString('base64') },
      },
    });
    expect(generatePreview).toHaveBeenCalledTimes(1);
  });

  it('returns an isolated Qwen comparison without mutating the Chatterbox profile', async () => {
    const profile = {
      ...readyProfile('v3'),
      languageId: 'hi',
      providerReferenceId: 'accepted-chatterbox-reference',
    };
    readVoiceProfile.mockResolvedValue(profile);
    isQwen3TtsPreviewEnabled.mockReturnValue(true);
    generateQwen3TtsModelPreview.mockResolvedValue({
      previewModel: 'qwen3-tts-1.7b-base',
      qwenCloneMode: 'speaker-embedding',
      enhancementMode: 'resemble-enhance',
      preview: { format: 'wav', base64: 'enhanced', createdAt: '2026-10-19T00:00:01.000Z' },
      comparison: {
        original: { format: 'wav', base64: 'original', createdAt: '2026-10-19T00:00:00.000Z' },
        enhanced: { format: 'wav', base64: 'enhanced', createdAt: '2026-10-19T00:00:01.000Z' },
      },
    });
    const { PATCH } = await import('@/app/api/voice-cloning/profile/route');

    const response = await PATCH(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'PATCH',
        body: JSON.stringify({
          profileId: profile.id,
          action: 'preview-model',
          previewModel: 'qwen3-tts-1.7b-base',
          enhancementMode: 'resemble-enhance',
        }),
      }) as never,
    );

    expect(response.status).toBe(200);
    await expect(response.json()).resolves.toMatchObject({
      profile: {
        provider: 'chatterbox',
        languageId: 'hi',
        preview: profile.preview,
      },
      modelPreview: {
        previewModel: 'qwen3-tts-1.7b-base',
        qwenCloneMode: 'speaker-embedding',
        comparison: { original: { base64: 'original' }, enhanced: { base64: 'enhanced' } },
      },
      previewModels: ['chatterbox-v3', 'qwen3-tts-1.7b-base'],
    });
    expect(generateQwen3TtsModelPreview).toHaveBeenCalledExactlyOnceWith(
      profile,
      'resemble-enhance',
    );
    expect(writeVoiceProfile).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({
        provider: 'chatterbox',
        providerReferenceId: 'accepted-chatterbox-reference',
        qwenPreviewCache: {
          cacheKey: 'qwen-cache-v1',
          result: expect.objectContaining({ previewModel: 'qwen3-tts-1.7b-base' }),
        },
      }),
    );
    expect(createProfile).not.toHaveBeenCalled();
  });

  it('does not allow a Qwen comparison to be accepted as the saved provider', async () => {
    readVoiceProfile.mockResolvedValue(readyProfile('v3'));
    isQwen3TtsPreviewEnabled.mockReturnValue(true);
    const { PATCH } = await import('@/app/api/voice-cloning/profile/route');

    const response = await PATCH(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'PATCH',
        body: JSON.stringify({
          profileId: 'vcp_ready',
          action: 'accept-preview',
          previewModel: 'qwen3-tts-1.7b-base',
        }),
      }) as never,
    );

    expect(response.status).toBe(400);
    expect(writeVoiceProfile).not.toHaveBeenCalled();
    expect(generateQwen3TtsModelPreview).not.toHaveBeenCalled();
  });

  it('persists Qwen as the active classroom engine without replacing Chatterbox identity', async () => {
    const qwenPreview = {
      previewModel: 'qwen3-tts-1.7b-base' as const,
      qwenCloneMode: 'speaker-embedding' as const,
      enhancementMode: 'standard' as const,
      preview: { format: 'wav', base64: 'original', createdAt: 'now' },
      comparison: {
        original: { format: 'wav', base64: 'original', createdAt: 'now' },
      },
    };
    const profile = {
      ...readyProfile('v3'),
      providerReferenceId: 'accepted-chatterbox-reference',
      qwenPreviewCache: { cacheKey: 'qwen-cache-v1', result: qwenPreview },
    };
    readVoiceProfile.mockResolvedValue(profile);
    isQwen3TtsPreviewEnabled.mockReturnValue(true);
    isQwen3TtsClassroomEnabled.mockReturnValue(true);
    const { PATCH } = await import('@/app/api/voice-cloning/profile/route');

    const response = await PATCH(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'PATCH',
        body: JSON.stringify({
          profileId: profile.id,
          action: 'activate-engine',
          previewModel: 'qwen3-tts-1.7b-base',
          enhancementMode: 'standard',
        }),
      }) as never,
    );

    expect(response.status).toBe(200);
    await expect(response.json()).resolves.toMatchObject({
      profile: {
        activeEngine: 'qwen3-tts',
        qwenEnhancementMode: 'standard',
        provider: 'chatterbox',
      },
    });
    expect(writeVoiceProfile).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({
        activeEngine: 'qwen3-tts',
        provider: 'chatterbox',
        providerReferenceId: 'accepted-chatterbox-reference',
        referenceAudioKey: profile.referenceAudioKey,
      }),
    );
  });

  it('rejects an ineffective Qwen Enhanced classroom preference', async () => {
    const profile = {
      ...readyProfile('v3'),
      qwenPreviewCache: {
        cacheKey: 'qwen-cache-v1',
        result: {
          previewModel: 'qwen3-tts-1.7b-base' as const,
          qwenCloneMode: 'speaker-embedding' as const,
          enhancementMode: 'standard' as const,
          preview: { format: 'wav', base64: 'original', createdAt: 'now' },
          comparison: {
            original: { format: 'wav', base64: 'original', createdAt: 'now' },
          },
        },
      },
    };
    readVoiceProfile.mockResolvedValue(profile);
    isQwen3TtsPreviewEnabled.mockReturnValue(true);
    isQwen3TtsClassroomEnabled.mockReturnValue(true);
    isVoiceEnhancementAllowed.mockReturnValue(false);
    const { PATCH } = await import('@/app/api/voice-cloning/profile/route');

    const response = await PATCH(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'PATCH',
        body: JSON.stringify({
          profileId: profile.id,
          action: 'activate-engine',
          previewModel: 'qwen3-tts-1.7b-base',
          enhancementMode: 'resemble-enhance',
        }),
      }) as never,
    );

    expect(response.status).toBe(400);
    expect(writeVoiceProfile).not.toHaveBeenCalled();
  });

  it('requires a genuine Enhanced Qwen preview before activating Enhanced narration', async () => {
    const profile = {
      ...readyProfile('v3'),
      qwenPreviewCache: {
        cacheKey: 'qwen-cache-v1',
        result: {
          previewModel: 'qwen3-tts-1.7b-base' as const,
          qwenCloneMode: 'speaker-embedding' as const,
          enhancementMode: 'resemble-enhance' as const,
          preview: { format: 'wav', base64: 'original', createdAt: 'now' },
          comparison: {
            original: { format: 'wav', base64: 'original', createdAt: 'now' },
            enhancementError: 'Enhancement failed',
          },
        },
      },
    };
    readVoiceProfile.mockResolvedValue(profile);
    isQwen3TtsPreviewEnabled.mockReturnValue(true);
    isQwen3TtsClassroomEnabled.mockReturnValue(true);
    isVoiceEnhancementAllowed.mockReturnValue(true);
    const { PATCH } = await import('@/app/api/voice-cloning/profile/route');

    const response = await PATCH(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'PATCH',
        body: JSON.stringify({
          profileId: profile.id,
          action: 'activate-engine',
          previewModel: 'qwen3-tts-1.7b-base',
          enhancementMode: 'resemble-enhance',
        }),
      }) as never,
    );

    expect(response.status).toBe(400);
    await expect(response.json()).resolves.toMatchObject({
      error: expect.stringContaining('successful Enhanced Qwen3-TTS preview'),
    });
    expect(writeVoiceProfile).not.toHaveBeenCalled();
  });

  it('rejects unsupported languages and mismatched phrase IDs clearly', async () => {
    const { POST } = await import('@/app/api/voice-cloning/profile/route');
    const unsupportedLanguage = new FormData();
    unsupportedLanguage.set('consent', 'true');
    unsupportedLanguage.set('languageId', 'xx');

    const languageResponse = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: unsupportedLanguage,
      }) as never,
    );
    expect(languageResponse.status).toBe(400);

    const proseLanguage = enrollmentForm();
    proseLanguage.set('languageId', 'Deliver the entire course in Hindi');
    const proseLanguageResponse = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: proseLanguage,
      }) as never,
    );
    expect(proseLanguageResponse.status).toBe(400);

    const malformedSettings = enrollmentForm();
    malformedSettings.set('phraseId', 'unknown-phrase');

    const settingsResponse = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: malformedSettings,
      }) as never,
    );
    expect(settingsResponse.status).toBe(400);
    expect(createProfile).not.toHaveBeenCalled();
  });

  it('rejects invalid one-paragraph recordings without creating a profile', async () => {
    normalizeVoiceEnrollmentRecording.mockRejectedValue(
      new VoiceRecordingQualityError(
        'too_quiet',
        'The recording is too quiet. Please try again a little closer to your microphone.',
      ),
    );
    const { POST } = await import('@/app/api/voice-cloning/profile/route');
    const formData = enrollmentForm();
    formData.set(
      'recording',
      new File([new Uint8Array([1, 2])], 'voice.webm', { type: 'audio/webm' }),
    );

    const response = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: formData,
      }) as never,
    );
    const data = await response.json();

    expect(response.status).toBe(202);
    expect(data).toMatchObject({
      success: true,
      status: 'queued',
    });
    await runScheduledEnrollment();
    const completed = await completedEnrollmentProfile();
    expect(completed).toMatchObject({
      success: true,
      status: 'failed',
      error: 'The recording is too quiet. Please try again a little closer to your microphone.',
    });
    expect(writeVoiceProfile).not.toHaveBeenCalled();
    expect(createVoiceProfileId).not.toHaveBeenCalled();
    expect(createProfile).not.toHaveBeenCalled();
  });

  it('creates a separate candidate without marking the existing profile for replacement', async () => {
    const existingProfile = readyProfile('v3');
    findCurrentVoiceProfile.mockResolvedValue(existingProfile);
    const { POST } = await import('@/app/api/voice-cloning/profile/route');
    const formData = enrollmentForm();
    formData.set(
      'recording',
      new File([new Uint8Array([1, 2, 3, 4])], 'replacement.webm', { type: 'audio/webm' }),
    );

    const response = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: formData,
      }) as never,
    );
    const data = await response.json();

    expect(response.status).toBe(202);
    expect(data).toMatchObject({ success: true, status: 'queued' });
    await runScheduledEnrollment();
    const completed = await completedEnrollmentProfile();
    expect(completed.profile.id).toBe('vcp_new');
    expect(writeVoiceProfile).toHaveBeenCalledWith(
      expect.objectContaining({
        id: 'vcp_new',
        replacesProfileId: undefined,
        status: 'processing',
      }),
    );
    expect(writeVoiceProfile).not.toHaveBeenCalledWith(
      expect.objectContaining({ id: 'vcp_ready', status: 'deleted' }),
    );
    expect(deleteVoiceProfileAssets).not.toHaveBeenCalled();
    expect(deleteProfile).not.toHaveBeenCalled();
  });

  it('reuses a running attempt when the client retries after an interrupted response', async () => {
    const { POST } = await import('@/app/api/voice-cloning/profile/route');
    const formData = enrollmentForm();
    formData.set(
      'recording',
      new File([new Uint8Array([1, 2, 3, 4])], 'voice.webm', { type: 'audio/webm' }),
    );

    const first = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: formData,
      }) as never,
    );
    const second = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: formData,
      }) as never,
    );

    expect(first.status).toBe(202);
    expect(second.status).toBe(202);
    expect(nextServerMocks.afterCallbacks).toHaveLength(1);
    await runScheduledEnrollment();
    expect(createProfile).toHaveBeenCalledTimes(1);
    expect(
      writeVoiceProfile.mock.calls.filter(([profile]) => profile.status === 'preview-ready'),
    ).toHaveLength(1);
  });

  it('starts a long enrollment without keeping the HTTP request open', async () => {
    const deferred = createDeferred<{ providerReferenceId: string }>();
    createProfile.mockImplementationOnce(({ profileId }) =>
      deferred.promise.then(() => ({ providerReferenceId: profileId })),
    );
    const { POST } = await import('@/app/api/voice-cloning/profile/route');
    const formData = enrollmentForm();
    formData.set(
      'recording',
      new File([new Uint8Array([1, 2, 3, 4])], 'voice.webm', { type: 'audio/webm' }),
    );

    const response = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: formData,
      }) as never,
    );
    const body = await response.json();
    expect(response.status).toBe(202);
    expect(body).toMatchObject({
      success: true,
      status: 'queued',
      attemptId: 'attempt-voice-test',
    });

    const run = nextServerMocks.afterCallbacks[0]();
    await Promise.resolve();
    const running = await completedEnrollmentProfile();
    expect(running).toMatchObject({ success: true, status: 'running' });

    deferred.resolve({ providerReferenceId: 'vcp_new' });
    await run;
    const completed = await completedEnrollmentProfile();
    expect(completed).toMatchObject({ success: true, status: 'completed' });
  });

  it('runs enrollment from materialized input after the initial request scope is gone', async () => {
    const { POST } = await import('@/app/api/voice-cloning/enrollment/route');
    const formData = enrollmentForm();
    formData.set(
      'recording',
      new File([new Uint8Array([4, 5, 6])], 'scoped.webm', { type: 'audio/webm' }),
    );

    const response = await POST(
      new Request('http://localhost/api/voice-cloning/enrollment', {
        method: 'POST',
        body: formData,
      }) as never,
    );
    formData.delete('recording');
    formData.set('referenceText', 'mutated after response');

    expect(response.status).toBe(202);
    await runScheduledEnrollment();
    const completed = await completedEnrollmentProfile();
    expect(completed).toMatchObject({ success: true, status: 'completed' });
    expect(normalizeVoiceEnrollmentRecording).toHaveBeenCalledWith(
      expect.objectContaining({
        bytes: new Uint8Array([4, 5, 6]),
        mimeType: 'audio/webm',
        fileName: 'scoped.webm',
      }),
    );
    expect(createProfile).toHaveBeenCalledWith(
      expect.objectContaining({
        referenceText: VOICE_ENROLLMENT_PARAGRAPH,
      }),
    );
  });

  it('returns a completed profile when the client reconnects after completion', async () => {
    const { POST } = await import('@/app/api/voice-cloning/profile/route');
    const formData = enrollmentForm();
    formData.set(
      'recording',
      new File([new Uint8Array([1, 2, 3, 4])], 'voice.webm', { type: 'audio/webm' }),
    );

    await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: formData,
      }) as never,
    );
    await runScheduledEnrollment();

    const completed = await completedEnrollmentProfile();
    expect(completed).toMatchObject({
      success: true,
      status: 'completed',
      profile: { id: 'vcp_new', status: 'preview-ready' },
    });
    expect(createProfile).toHaveBeenCalledTimes(1);
  });

  it('surfaces genuine provider failures as failed enrollment status', async () => {
    createProfile.mockRejectedValueOnce(new Error('provider unreachable'));
    const { POST } = await import('@/app/api/voice-cloning/profile/route');
    const formData = enrollmentForm();
    formData.set(
      'recording',
      new File([new Uint8Array([1, 2, 3, 4])], 'voice.webm', { type: 'audio/webm' }),
    );

    const response = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: formData,
      }) as never,
    );
    expect(response.status).toBe(202);
    await runScheduledEnrollment();

    const failed = await completedEnrollmentProfile();
    expect(failed).toMatchObject({
      success: true,
      status: 'failed',
      phase: 'provider_registration',
      failedPhase: 'provider_registration',
      error: 'provider unreachable',
    });
    expect(writeVoiceProfile).toHaveBeenCalledWith(
      expect.objectContaining({
        id: 'vcp_new',
        status: 'failed',
        failurePhase: 'provider_registration',
      }),
    );
  });

  it('classifies provider registration rejection before any preview call', async () => {
    createProfile.mockRejectedValueOnce(
      new TeachingVoiceProviderOperationError(
        'Teaching Voice service rejected the request or failed to generate audio.',
        502,
        {
          provider: 'chatterbox',
          endpoint: '/profiles',
          operation: 'provider_registration',
          providerStatus: 400,
          providerContentType: 'application/json',
          providerDetail: 'reference must be a readable, nonempty WAV',
        },
      ),
    );
    const { POST } = await import('@/app/api/voice-cloning/enrollment/route');
    const formData = enrollmentForm();
    formData.set(
      'recording',
      new File([new Uint8Array([1, 2, 3, 4])], 'voice.webm', { type: 'audio/webm' }),
    );

    const response = await POST(
      new Request('http://localhost/api/voice-cloning/enrollment', {
        method: 'POST',
        body: formData,
      }) as never,
    );
    expect(response.status).toBe(202);
    await runScheduledEnrollment();

    const failed = await completedEnrollmentProfile();
    expect(failed).toMatchObject({
      success: true,
      status: 'failed',
      phase: 'provider_registration',
      failedPhase: 'provider_registration',
      error: 'Teaching Voice service rejected the request or failed to generate audio.',
    });
    expect(createProfile).toHaveBeenCalledTimes(1);
    expect(generatePreview).not.toHaveBeenCalled();
  });

  it('classifies preview synthesis failure after successful provider registration', async () => {
    generatePreview.mockRejectedValueOnce(
      new TeachingVoiceProviderOperationError(
        'Teaching Voice service rejected the request or failed to generate audio.',
        502,
        {
          provider: 'chatterbox',
          endpoint: '/synthesize',
          operation: 'preview_generation',
          providerStatus: 500,
          providerContentType: 'application/json',
          providerDetail: 'voice synthesis or WAV serialization failed',
        },
      ),
    );
    const { POST } = await import('@/app/api/voice-cloning/enrollment/route');
    const formData = enrollmentForm();
    formData.set(
      'recording',
      new File([new Uint8Array([1, 2, 3, 4])], 'voice.webm', { type: 'audio/webm' }),
    );

    const response = await POST(
      new Request('http://localhost/api/voice-cloning/enrollment', {
        method: 'POST',
        body: formData,
      }) as never,
    );
    expect(response.status).toBe(202);
    await runScheduledEnrollment();

    const failed = await completedEnrollmentProfile();
    expect(failed).toMatchObject({
      success: true,
      status: 'failed',
      phase: 'preview_generation',
      failedPhase: 'preview_generation',
      error: 'Teaching Voice service rejected the request or failed to generate audio.',
    });
    expect(createProfile).toHaveBeenCalledTimes(1);
    expect(generatePreview).toHaveBeenCalledTimes(1);
    expect(masterGeneratedVoiceAudio).not.toHaveBeenCalled();
  });

  it('recovers a profile created before the client receives the response', async () => {
    const completedProfile: VoiceProfile = {
      ...readyProfile('v3'),
      id: 'vcp_completed',
      provider: 'qwen3',
      modelVariant: undefined,
      generationSettings: undefined,
      enrollmentAttemptId: 'attempt-voice-test',
      status: 'preview-ready',
      draftPreview: {
        config: { languageId: 'en' },
        preview: { format: 'wav', base64: 'ready', createdAt: '2026-08-12T00:00:00.000Z' },
      },
    };
    findVoiceProfileByEnrollmentAttempt.mockResolvedValue(completedProfile);
    const { POST } = await import('@/app/api/voice-cloning/profile/route');
    const formData = enrollmentForm();
    formData.set(
      'recording',
      new File([new Uint8Array([1, 2, 3, 4])], 'voice.webm', { type: 'audio/webm' }),
    );

    const response = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: formData,
      }) as never,
    );
    const data = await response.json();

    expect(response.status).toBe(200);
    expect(data).toMatchObject({
      success: true,
      status: 'completed',
      profile: { id: 'vcp_completed', status: 'preview-ready' },
    });
    expect(nextServerMocks.afterCallbacks).toHaveLength(0);
    expect(createProfile).not.toHaveBeenCalled();
  });

  it('delete then re-enroll starts an independent new attempt', async () => {
    readVoiceProfile.mockResolvedValueOnce(readyProfile('v3'));
    const { DELETE, POST } = await import('@/app/api/voice-cloning/profile/route');
    const deleteUrl = new URL('http://localhost/api/voice-cloning/profile?profileId=vcp_ready');
    const deleted = await DELETE(
      Object.assign(new Request(deleteUrl), { nextUrl: deleteUrl }) as never,
    );
    expect(deleted.status).toBe(200);

    const formData = enrollmentForm();
    formData.set('attemptId', 'attempt-after-delete');
    formData.set(
      'recording',
      new File([new Uint8Array([1, 2, 3, 4])], 'voice.webm', { type: 'audio/webm' }),
    );
    const response = await POST(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'POST',
        body: formData,
      }) as never,
    );
    expect(response.status).toBe(202);
    await runScheduledEnrollment();
    const completed = await completedEnrollmentProfile('attempt-after-delete');
    expect(completed).toMatchObject({
      success: true,
      status: 'completed',
      profile: { id: 'vcp_new' },
    });
    expect(deleteProfile).toHaveBeenCalledWith({ providerReferenceId: 'vcp_ready' });
  });

  it('uses preview enhancement eligibility for Hindi-conditioned Chatterbox', async () => {
    readVoiceProfile.mockResolvedValue(readyProfile('v3'));
    isVoiceEnhancementAllowed.mockReturnValue(true);
    processChatterboxAudioVariants.mockResolvedValue({
      original: { audio: new Uint8Array([3, 3]), format: 'wav' },
      enhanced: { audio: new Uint8Array([8, 8]), format: 'wav' },
    });
    const { PATCH } = await import('@/app/api/voice-cloning/profile/route');

    const response = await PATCH(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'PATCH',
        body: JSON.stringify({
          profileId: 'vcp_ready',
          action: 'preview-model',
          modelVariant: 'v3',
          languageId: 'hi',
          previewTextLanguageId: 'en',
          enhancementMode: 'resemble-enhance',
        }),
      }) as never,
    );

    expect(response.status).toBe(200);
    expect(readVoiceProfile).toHaveBeenCalledWith('vcp_ready', 'local-faculty');
    expect(generatePreview).toHaveBeenCalledTimes(1);
    expect(generatePreview).toHaveBeenCalledWith(
      expect.objectContaining({ language: 'hi', text: getVoicePreviewText('en', 'chatterbox') }),
    );
    expect(isVoiceEnhancementAllowed).toHaveBeenCalledWith('chatterbox', 'hi', 'preview');
    expect(processChatterboxAudioVariants).toHaveBeenCalledWith(
      expect.objectContaining({ audio: new Uint8Array([1, 2]) }),
      expect.objectContaining({ attemptEnhancement: true, languageId: 'hi' }),
    );
    expect(writeVoiceProfile).toHaveBeenCalledWith(
      expect.objectContaining({
        id: 'vcp_ready',
        referenceAudioKey: '/private/reference.wav',
        languageId: 'en',
        draftPreview: expect.objectContaining({
          config: expect.objectContaining({
            modelVariant: 'v3',
            languageId: 'hi',
            enhancementMode: 'resemble-enhance',
          }),
          comparison: expect.objectContaining({
            original: expect.any(Object),
            enhanced: expect.any(Object),
          }),
        }),
      }),
    );
  });

  it('previews V2 and V3 from the same persisted reference without re-recording', async () => {
    readVoiceProfile.mockResolvedValue(readyProfile('v2'));
    const { PATCH } = await import('@/app/api/voice-cloning/profile/route');

    await PATCH(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'PATCH',
        body: JSON.stringify({
          profileId: 'vcp_ready',
          action: 'preview-model',
          modelVariant: 'v2',
          languageId: 'en',
          generationSettings: RECOMMENDED_VOICE_GENERATION_SETTINGS,
        }),
      }) as never,
    );
    await PATCH(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'PATCH',
        body: JSON.stringify({
          profileId: 'vcp_ready',
          action: 'preview-model',
          modelVariant: 'v3',
          languageId: 'en',
          generationSettings: VOICE_SETTINGS_PRESETS['accent-test'],
        }),
      }) as never,
    );

    expect(referenceAudioExists).toHaveBeenCalledWith('/private/reference.wav');
    expect(createProfile).toHaveBeenCalledWith(
      expect.objectContaining({
        modelVariant: 'v2',
        language: 'en',
        referenceAudioKey: '/private/reference.wav',
        generationSettings: RECOMMENDED_VOICE_GENERATION_SETTINGS,
      }),
    );
    expect(createProfile).toHaveBeenCalledWith(
      expect.objectContaining({
        modelVariant: 'v3',
        language: 'en',
        referenceAudioKey: '/private/reference.wav',
        generationSettings: VOICE_SETTINGS_PRESETS['accent-test'],
      }),
    );
    expect(writeVoiceProfile).toHaveBeenLastCalledWith(
      expect.objectContaining({
        modelVariant: 'v2',
        languageId: 'en',
        generationSettings: RECOMMENDED_VOICE_GENERATION_SETTINGS,
        draftPreview: expect.objectContaining({
          config: {
            modelVariant: 'v3',
            languageId: 'en',
            previewTextLanguageId: 'en',
            generationSettings: VOICE_SETTINGS_PRESETS['accent-test'],
            enhancementMode: 'standard',
          },
        }),
      }),
    );
  });

  it('persists accepted preview config while preserving every older voice and reference', async () => {
    readVoiceProfile
      .mockResolvedValueOnce({
        ...readyProfile('v2'),
        replacesProfileId: 'vcp_old',
        draftPreview: {
          config: {
            modelVariant: 'v3',
            languageId: 'hi',
            previewTextLanguageId: 'en',
            generationSettings: VOICE_SETTINGS_PRESETS['accent-test'],
          },
          preview: { format: 'wav', base64: 'new', createdAt: '2026-08-12T00:00:00.000Z' },
        },
      })
      .mockResolvedValueOnce({
        ...readyProfile('v2'),
        id: 'vcp_old',
        providerReferenceId: 'ref-old',
      });
    const { PATCH } = await import('@/app/api/voice-cloning/profile/route');

    const response = await PATCH(
      new Request('http://localhost/api/voice-cloning/profile', {
        method: 'PATCH',
        body: JSON.stringify({
          profileId: 'vcp_ready',
          action: 'accept-preview',
          modelVariant: 'v3',
          languageId: 'hi',
          generationSettings: VOICE_SETTINGS_PRESETS['accent-test'],
        }),
      }) as never,
    );
    const data = await response.json();

    expect(response.status).toBe(200);
    expect(data.profile.modelVariant).toBe('v3');
    expect(data.profile.language).toBe('en');
    expect(data.profile.languageId).toBe('hi');
    expect(data.profile.previewTextLanguageId).toBe('en');
    expect(data.profile.generationSettings).toEqual(VOICE_SETTINGS_PRESETS['accent-test']);
    expect(writeVoiceProfile).not.toHaveBeenCalledWith(
      expect.objectContaining({ id: 'vcp_old', status: 'deleted' }),
    );
    expect(deleteVoiceProfileAssets).not.toHaveBeenCalled();
    expect(deleteProfile).not.toHaveBeenCalled();
    expect(writeVoiceProfile).toHaveBeenCalledWith(
      expect.objectContaining({
        modelVariant: 'v3',
        language: 'en',
        languageId: 'hi',
        previewTextLanguageId: 'en',
        generationSettings: VOICE_SETTINGS_PRESETS['accent-test'],
        referenceAudioKey: '/private/reference.wav',
        preview: { format: 'wav', base64: 'new', createdAt: '2026-08-12T00:00:00.000Z' },
        draftPreview: undefined,
      }),
    );
  });
});

describe('Chatterbox provider model routing', () => {
  beforeEach(() => {
    vi.resetModules();
    vi.doUnmock('@/lib/server/teaching-voice-readiness');
    vi.doUnmock('@/lib/voice-cloning/config');
    vi.stubEnv('VOICE_CLONING_BASE_URL', 'http://voice.local');
    vi.stubEnv('VOICE_CLONING_TIMEOUT_MS', '1000');
  });

  it('sends explicit V2 and V3 model variants to the service', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, _init?: RequestInit) => {
      if (String(input).endsWith('/synthesize')) {
        return new Response(new Uint8Array([1]), {
          status: 200,
          headers: { 'content-type': 'audio/wav' },
        });
      }
      return new Response(JSON.stringify({ providerReferenceId: 'vcp_ready' }), { status: 200 });
    });
    vi.stubGlobal('fetch', fetchMock);
    const { ChatterboxVoiceCloningProvider } =
      await import('@/lib/voice-cloning/providers/chatterbox');
    const provider = new ChatterboxVoiceCloningProvider();

    await provider.createProfile({
      profileId: 'vcp_ready',
      referenceAudioKey: '/private/reference.wav',
      language: 'en',
      modelVariant: 'v2',
      generationSettings: RECOMMENDED_VOICE_GENERATION_SETTINGS,
    });
    await provider.synthesize({
      providerReferenceId: 'vcp_ready',
      text: 'Hello class',
      language: 'hi',
      modelVariant: 'v3',
      generationSettings: VOICE_SETTINGS_PRESETS['accent-test'],
    });

    expect(JSON.parse(String(fetchMock.mock.calls[0][1]?.body))).toMatchObject({
      modelVariant: 'v2',
    });
    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).toMatchObject({
      modelVariant: 'v3',
      language: 'hi',
      generationSettings: VOICE_SETTINGS_PRESETS['accent-test'],
    });
  });
});
