export const PAPERCLIP_CONSENT_STORAGE_KEY = 'crossbar_paperclip_external_service_acknowledged';

export const readPaperclipAcknowledgement = (storage) => {
  try {
    return storage.getItem(PAPERCLIP_CONSENT_STORAGE_KEY) === '1';
  } catch {
    return false;
  }
};

export const rememberPaperclipAcknowledgement = (storage) => {
  try {
    storage.setItem(PAPERCLIP_CONSENT_STORAGE_KEY, '1');
  } catch {
    // The in-memory UI state still records acceptance for the current page.
  }
};

export const enforcePaperclipAcknowledgement = (enabledAgents, acknowledged) => (
  acknowledged
    ? enabledAgents
    : { ...enabledAgents, paperclip: false }
);
