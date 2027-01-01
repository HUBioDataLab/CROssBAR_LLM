const STORAGE_KEY = 'crossbar_llm_api_keys';

/** Provider -> the user's own API key. Kept for this browser tab only. */
export const loadLlmKeys = () => {
  try {
    const saved = JSON.parse(sessionStorage.getItem(STORAGE_KEY));
    return saved && typeof saved === 'object' && !Array.isArray(saved) ? saved : {};
  } catch {
    return {};
  }
};

export const saveLlmKeys = (keys) => {
  try {
    const entries = Object.entries(keys)
      .map(([provider, key]) => [provider, key.trim()])
      .filter(([, key]) => key);
    if (entries.length) sessionStorage.setItem(STORAGE_KEY, JSON.stringify(Object.fromEntries(entries)));
    else sessionStorage.removeItem(STORAGE_KEY);
  } catch {
    // Storage is a convenience: the key still works until the page reloads.
  }
};

/** The key for the selected provider only, so no key reaches another provider. */
export const llmKeyFor = (keys, provider) => (keys[provider] || '').trim();
