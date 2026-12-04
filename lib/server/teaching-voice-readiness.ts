import { constants } from 'node:fs';
import { access } from 'node:fs/promises';
import path from 'node:path';
import {
  getMing3TtsPreviewServiceConfig,
  getQwen3TtsPreviewServiceConfig,
  getTeachingVoiceServiceConfig,
  getVoiceCloningBaseUrl,
  getVoiceEnhancementConfig,
} from '@/lib/voice-cloning/config';

type LocalVoiceProvider = 'chatterbox' | 'indicf5' | 'ming3-tts' | 'qwen3-tts';

export async function isLocalVoiceServiceReady(provider: LocalVoiceProvider): Promise<boolean> {
  try {
    const endpoint = {
      chatterbox: getVoiceCloningBaseUrl,
      indicf5: () => getTeachingVoiceServiceConfig('indicf5').baseUrl,
      'ming3-tts': () => getMing3TtsPreviewServiceConfig().baseUrl,
      'qwen3-tts': () => getQwen3TtsPreviewServiceConfig().baseUrl,
    }[provider]();
    if (!endpoint) return false;
    const response = await fetch(`${endpoint}/health`, {
      cache: 'no-store',
      redirect: 'error',
      signal: AbortSignal.timeout(1500),
    });
    if (!response.ok) return false;
    const health = await response.json();
    if (health?.provider !== provider) return false;
    // IndicF5 initializes on first use. Its health endpoint can confirm the
    // service is reachable before the model is loaded.
    if (provider === 'indicf5')
      return health.error == null && typeof health.modelLoaded === 'boolean';
    return health.ok === true && health.modelLoaded === true;
  } catch {
    return false;
  }
}

export async function isVoiceEnhancementWorkerConfigured(): Promise<boolean> {
  try {
    const { enabled, workerPath, pythonExecutable } = getVoiceEnhancementConfig();
    if (!enabled) return false;
    await access(workerPath, constants.R_OK);
    if (pythonExecutable.includes(path.sep)) {
      await access(pythonExecutable, constants.X_OK);
      return true;
    }
    const candidates = (process.env.PATH ?? '').split(path.delimiter).filter(Boolean);
    await Promise.any(
      candidates.map((dir) => access(path.join(dir, pythonExecutable), constants.X_OK)),
    );
    return true;
  } catch {
    return false;
  }
}
