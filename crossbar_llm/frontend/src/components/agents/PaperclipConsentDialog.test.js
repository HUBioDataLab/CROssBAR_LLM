import React from 'react';
import { fireEvent, render, screen } from '@testing-library/react';
import PaperclipConsentDialog from './PaperclipConsentDialog';

test('explains Paperclip and acknowledges external-service use', () => {
  const onAcknowledge = jest.fn();
  render(
    <PaperclipConsentDialog
      open
      onClose={jest.fn()}
      onAcknowledge={onAcknowledge}
    />,
  );

  expect(screen.getByRole('heading', { name: 'Enable Paperclip' })).toBeTruthy();
  expect(screen.getByText(/external scientific literature retrieval service provided by GXL/i)).toBeTruthy();
  expect(screen.getByText(/Relevant search queries are transmitted to Paperclip/i)).toBeTruthy();
  expect(screen.getByRole('link', { name: 'Terms of Service' }).getAttribute('href')).toBe(
    'https://gxl.ai/terms-of-service',
  );
  expect(screen.getByRole('link', { name: 'Privacy Notice' }).getAttribute('href')).toBe(
    'https://gxl.ai/privacy-notice',
  );

  fireEvent.click(screen.getByRole('button', { name: 'I understand' }));
  expect(onAcknowledge).toHaveBeenCalledTimes(1);
});

test('can be dismissed without acknowledging', () => {
  const onClose = jest.fn();
  const onAcknowledge = jest.fn();
  render(
    <PaperclipConsentDialog
      open
      onClose={onClose}
      onAcknowledge={onAcknowledge}
    />,
  );

  fireEvent.keyDown(document, { key: 'Escape' });

  expect(onClose).toHaveBeenCalled();
  expect(onAcknowledge).not.toHaveBeenCalled();
});
