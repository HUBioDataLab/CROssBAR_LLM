import { llmKeyFor, loadLlmKeys, saveLlmKeys } from './llmKeys';

beforeEach(() => {
  sessionStorage.clear();
  localStorage.clear();
});

test('a key is only returned for its own provider', () => {
  const keys = { openai: ' sk-user ' };
  expect(llmKeyFor(keys, 'openai')).toBe('sk-user');
  expect(llmKeyFor(keys, 'anthropic')).toBe('');
});

test('keys survive a reload of the tab and never reach localStorage', () => {
  saveLlmKeys({ openai: ' sk-user ', groq: '  ' });
  expect(loadLlmKeys()).toEqual({ openai: 'sk-user' });
  expect(localStorage.length).toBe(0);
});

test('clearing the last key clears the storage', () => {
  saveLlmKeys({ openai: 'sk-user' });
  saveLlmKeys({ openai: '' });
  expect(sessionStorage.length).toBe(0);
});

test('broken storage is treated as empty', () => {
  sessionStorage.setItem('crossbar_llm_api_keys', '{oops');
  expect(loadLlmKeys()).toEqual({});
});
