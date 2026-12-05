import React from 'react';
import {
  Box,
  Button,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  Link,
  Typography,
} from '@mui/material';
import WarningAmberRoundedIcon from '@mui/icons-material/WarningAmberRounded';

/** Explain Paperclip's external-service boundary before first use. */
function PaperclipConsentDialog({ open, onClose, onAcknowledge }) {
  return (
    <Dialog
      open={open}
      onClose={onClose}
      maxWidth="sm"
      fullWidth
      aria-labelledby="paperclip-consent-title"
      PaperProps={{ sx: { borderRadius: '16px' } }}
    >
      <DialogTitle id="paperclip-consent-title">
        <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
          <WarningAmberRoundedIcon color="warning" />
          <Typography component="span" variant="h6" sx={{ fontWeight: 600 }}>
            Enable Paperclip
          </Typography>
        </Box>
      </DialogTitle>

      <DialogContent>
        <Typography variant="body2" paragraph>
          Paperclip is an external scientific literature retrieval service provided by GXL.
        </Typography>
        <Typography variant="body2" paragraph>
          CROssBAR-LLM uses your personal Paperclip API key to retrieve scientific evidence.
          Relevant search queries are transmitted to Paperclip when this agent is enabled.
        </Typography>
        <Typography variant="body2">
          Use of Paperclip is subject to its{' '}
          <Link
            href="https://gxl.ai/terms-of-service"
            target="_blank"
            rel="noreferrer"
          >
            Terms of Service
          </Link>{' '}
          and{' '}
          <Link
            href="https://gxl.ai/privacy-notice"
            target="_blank"
            rel="noreferrer"
          >
            Privacy Notice
          </Link>
        </Typography>
      </DialogContent>

      <DialogActions sx={{ px: 3, pb: 2.5 }}>
        <Button
          variant="contained"
          color="warning"
          onClick={onAcknowledge}
          sx={{ borderRadius: '8px', textTransform: 'none', fontWeight: 600 }}
        >
          I understand
        </Button>
      </DialogActions>
    </Dialog>
  );
}

export default PaperclipConsentDialog;
