import {
  PAPERCLIP_CONSENT_STORAGE_KEY,
  enforcePaperclipAcknowledgement,
  readPaperclipAcknowledgement,
  rememberPaperclipAcknowledgement,
} from './paperclipConsent';

const memoryStorage = () => {
  const values = new Map();
  return {
    getItem: (key) => values.get(key) || null,
    setItem: (key, value) => values.set(key, value),
  };
};

test('remembers Paperclip acknowledgement in browser storage', () => {
  const storage = memoryStorage();

  expect(readPaperclipAcknowledgement(storage)).toBe(false);
  rememberPaperclipAcknowledgement(storage);
  expect(storage.getItem(PAPERCLIP_CONSENT_STORAGE_KEY)).toBe('1');
  expect(readPaperclipAcknowledgement(storage)).toBe(true);
});

test('forces an old saved Paperclip-on setting off until acknowledged', () => {
  const enabled = {
    knowledge_graph: true,
    paperclip: true,
    pubtator3: true,
  };

  expect(enforcePaperclipAcknowledgement(enabled, false)).toEqual({
    knowledge_graph: true,
    paperclip: false,
    pubtator3: true,
  });
  expect(enforcePaperclipAcknowledgement(enabled, true)).toBe(enabled);
});

test('blocked browser storage fails safely', () => {
  const blockedStorage = {
    getItem: () => { throw new Error('blocked'); },
    setItem: () => { throw new Error('blocked'); },
  };

  expect(readPaperclipAcknowledgement(blockedStorage)).toBe(false);
  expect(() => rememberPaperclipAcknowledgement(blockedStorage)).not.toThrow();
});
