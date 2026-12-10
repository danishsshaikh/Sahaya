import { TeachingVoiceError } from '@/lib/voice-cloning/types';

const cursors = new Map<string, number>();

export function localTtsEndpoints(value: string | undefined, fallback: string): string[] {
  const urls = value
    ?.split(',')
    .map((url) => url.trim().replace(/\/$/, ''))
    .filter(Boolean);
  return urls?.length ? urls : [fallback];
}

/** Select a healthy worker before sending a profile, transcript or synthesis request. */
export async function selectLocalTtsInstance(urls: string[]): Promise<string> {
  if (urls.length === 1) return urls[0];
  const key = urls.join(',');
  const offset = cursors.get(key) ?? 0;
  cursors.set(key, (offset + 1) % urls.length);
  const available = await Promise.all(
    urls.map(async (url) => {
      try {
        const response = await fetch(`${url}/health`, { signal: AbortSignal.timeout(2000) });
        if (!response.ok) return false;
        const health = (await response.json()) as { ok?: boolean; modelLoaded?: boolean };
        return health.ok === true && health.modelLoaded === true;
      } catch {
        return false;
      }
    }),
  );
  for (let index = 0; index < urls.length; index += 1) {
    const candidate = (offset + index) % urls.length;
    if (available[candidate]) return urls[candidate];
  }
  throw new TeachingVoiceError('No configured local voice instance is ready.', 503);
}
