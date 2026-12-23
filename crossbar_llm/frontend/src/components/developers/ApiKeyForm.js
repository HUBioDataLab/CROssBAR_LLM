import React, { useEffect, useRef, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Checkbox,
  CircularProgress,
  FormControlLabel,
  FormHelperText,
  TextField,
  Typography,
  alpha,
  useTheme,
} from '@mui/material';
import KeyRoundedIcon from '@mui/icons-material/KeyRounded';
import WarningAmberRoundedIcon from '@mui/icons-material/WarningAmberRounded';
import { requestApiKey } from '../../services/api';
import { CopyButton, INK, MONO_FONT } from './CodeBlock';
import { KEY_ENV_NAME } from './snippets';

// Mirrors ApiKeyRequest in crossbar_llm/api/schemas/kg.py.
const NAME_MIN = 2;
const NAME_MAX = 100;
const PURPOSE_MIN = 20;
const PURPOSE_MAX = 1000;
const EMAIL_MAX = 254;
const EMAIL_PATTERN = /^[^\s@]+@[^\s@.]+(\.[^\s@.]+)+$/;
const REQUEST_TIMEOUT_MS = 30000;

const EMPTY_FORM = { name: '', email: '', purpose: '', acceptTerms: false };
const ALL_TOUCHED = { name: true, email: true, purpose: true, acceptTerms: true };
const FIELD_NAMES = { name: 'Name', email: 'E-mail', purpose: 'Purpose', accept_terms: 'Terms' };

/*
 * The last issued key, kept in memory outside the component. The key is shown
 * only once, so it must survive the page being unmounted (switching tabs, or a
 * response that lands after the visitor left). It is never written to storage,
 * and a reload drops it, which the beforeunload prompt below warns about.
 */
let lastIssuedKey = null;

/** @param {{ name: string, email: string, purpose: string, acceptTerms: boolean }} form */
function validate(form) {
  const errors = {};
  if (form.name.trim().length < NAME_MIN) errors.name = 'Please enter your name.';
  if (!EMAIL_PATTERN.test(form.email.trim())) errors.email = 'Please enter a valid e-mail address.';
  if (form.purpose.trim().length < PURPOSE_MIN) {
    errors.purpose = `A sentence or two, please (at least ${PURPOSE_MIN} characters).`;
  }
  if (!form.acceptTerms) errors.acceptTerms = 'Please accept the terms to get a key.';
  return errors;
}

/** Turn an axios error from POST /v1/kg/keys into a message for the visitor. */
function describeError(error) {
  const detail = error?.response?.data?.detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail) && detail.length > 0) {
    const messages = detail
      .filter((item) => item?.msg)
      .map((item) => {
        const field = FIELD_NAMES[item.loc?.[item.loc.length - 1]];
        return field ? `${field}: ${item.msg}` : item.msg;
      });
    return messages.join(' · ') || 'Some fields are not valid.';
  }
  if (error?.code === 'ECONNABORTED') return 'The server took too long to answer. Please try again.';
  if (error?.response?.status === 429) return 'Too many requests. Please try again later.';
  if (!error?.response) return 'Could not reach the server. Check your connection and try again.';
  return 'The key could not be issued. Please try again later.';
}

/** Ask before leaving the page while a shown-once key is on screen. */
function useLeaveWarning(isActive) {
  useEffect(() => {
    if (!isActive) return undefined;
    const warn = (event) => {
      event.preventDefault();
      event.returnValue = '';
    };
    window.addEventListener('beforeunload', warn);
    return () => window.removeEventListener('beforeunload', warn);
  }, [isActive]);
}

function InkLine({ text, copyLabel, fontSize, testId }) {
  return (
    <Box sx={{
      display: 'flex',
      alignItems: 'center',
      gap: 1,
      pl: 2,
      pr: 0.75,
      py: 1,
      borderRadius: '12px',
      backgroundColor: INK.surface,
      border: `1px solid ${INK.edge}`,
    }}>
      <Typography
        component="code"
        data-testid={testId}
        sx={{ fontFamily: MONO_FONT, fontSize, color: '#e6edf7', wordBreak: 'break-all', flexGrow: 1, userSelect: 'all' }}
      >
        {text}
      </Typography>
      <CopyButton text={text} label={copyLabel} />
    </Box>
  );
}

function IssuedKey({ issued, onReset }) {
  const headingRef = useRef(null);
  const exportLine = `export ${KEY_ENV_NAME}="${issued.api_key}"`;

  useEffect(() => { headingRef.current?.focus(); }, []);
  useLeaveWarning(true);

  return (
    <Box role="status">
      <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, mb: 1.5 }}>
        <KeyRoundedIcon sx={{ color: '#4ade80' }} />
        <Typography ref={headingRef} tabIndex={-1} variant="h6" component="h3" sx={{ fontWeight: 700, outline: 'none' }}>
          Your key is ready
        </Typography>
      </Box>

      <InkLine text={issued.api_key} copyLabel="Copy key" fontSize="0.82rem" testId="issued-api-key" />

      <Alert severity="warning" icon={<WarningAmberRoundedIcon />} sx={{ mt: 2, borderRadius: '12px' }}>
        Copy it now: this is the only time the key is shown. We store just a hash of it, so it cannot
        be recovered; if you lose it, request a new one. Keep it out of source code and shared notebooks.
      </Alert>

      <Typography variant="body2" sx={{ mt: 2.5, mb: 1, color: 'text.secondary' }}>
        Put it in your environment; every example on this page reads it from there:
      </Typography>
      <InkLine text={exportLine} copyLabel="Copy export line" fontSize="0.76rem" />

      <Typography variant="caption" component="p" sx={{ mt: 2, color: 'text.secondary' }}>
        Key id <code>{issued.key_id}</code> · limits {issued.limits.rate_limit.split(';').join(', ')},
        {' '}{issued.limits.max_concurrent} requests at a time.
      </Typography>
      <Button onClick={onReset} size="small" sx={{ mt: 1.5, textTransform: 'none' }}>
        I have saved it, request another key
      </Button>
    </Box>
  );
}

/**
 * Self-service key request: name, e-mail and purpose in, a key shown once out.
 * @param {{ isAvailable: boolean, unavailableNotice?: React.ReactNode }} props
 *   `unavailableNotice` replaces the default "not available" message.
 */
export default function ApiKeyForm({ isAvailable, unavailableNotice }) {
  const theme = useTheme();
  const [form, setForm] = useState(EMPTY_FORM);
  const [touched, setTouched] = useState({});
  const [isSubmitting, setIsSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState('');
  const [issued, setIssued] = useState(lastIssuedKey);
  const inFlight = useRef(false);
  const isMounted = useRef(true);

  useEffect(() => {
    isMounted.current = true;
    return () => { isMounted.current = false; };
  }, []);

  const errors = validate(form);
  const update = (field) => (event) => {
    const value = field === 'acceptTerms' ? event.target.checked : event.target.value;
    setForm((previous) => ({ ...previous, [field]: value }));
  };
  const touch = (field) => () => setTouched((previous) => ({ ...previous, [field]: true }));
  const fieldError = (field) => (touched[field] ? errors[field] : undefined);

  const handleSubmit = async (event) => {
    event.preventDefault();
    setTouched(ALL_TOUCHED);
    if (!isAvailable || inFlight.current || Object.keys(errors).length > 0) return;
    inFlight.current = true;
    setIsSubmitting(true);
    setSubmitError('');
    try {
      const result = await requestApiKey(
        {
          name: form.name.trim(),
          email: form.email.trim(),
          purpose: form.purpose.trim(),
          accept_terms: true,
        },
        { timeout: REQUEST_TIMEOUT_MS },
      );
      lastIssuedKey = result;
      if (isMounted.current) {
        setIssued(result);
        setForm(EMPTY_FORM);
        setTouched({});
      }
    } catch (error) {
      if (isMounted.current) setSubmitError(describeError(error));
    } finally {
      inFlight.current = false;
      if (isMounted.current) setIsSubmitting(false);
    }
  };

  const handleReset = () => {
    lastIssuedKey = null;
    setIssued(null);
  };

  if (issued) {
    return <IssuedKey issued={issued} onReset={handleReset} />;
  }

  return (
    <Box component="form" noValidate onSubmit={handleSubmit} aria-label="Request an API key">
      {!isAvailable && (unavailableNotice || (
        <Alert severity="info" sx={{ mb: 2.5, borderRadius: '12px' }}>
          Self-service keys are not available on this server right now. Contact the CROssBAR team for access.
        </Alert>
      ))}
      <Box sx={{ display: 'grid', gap: 2, gridTemplateColumns: { xs: '1fr', sm: '1fr 1fr' } }}>
        <TextField
          label="Name"
          autoComplete="name"
          value={form.name}
          onChange={update('name')}
          onBlur={touch('name')}
          error={Boolean(fieldError('name'))}
          helperText={fieldError('name') || 'You, or your project or lab.'}
          inputProps={{ maxLength: NAME_MAX }}
          disabled={!isAvailable}
          required
        />
        <TextField
          label="E-mail"
          type="email"
          autoComplete="email"
          value={form.email}
          onChange={update('email')}
          onBlur={touch('email')}
          error={Boolean(fieldError('email'))}
          helperText={fieldError('email') || 'Only used to reach you about your key.'}
          inputProps={{ maxLength: EMAIL_MAX }}
          disabled={!isAvailable}
          required
        />
      </Box>
      <TextField
        label="What will you use it for?"
        placeholder="e.g. A BioAgents data source for drug–target questions in our lab, a few hundred queries a day."
        value={form.purpose}
        onChange={update('purpose')}
        onBlur={touch('purpose')}
        error={Boolean(fieldError('purpose'))}
        helperText={fieldError('purpose') || `${form.purpose.trim().length}/${PURPOSE_MAX}`}
        inputProps={{ maxLength: PURPOSE_MAX }}
        disabled={!isAvailable}
        multiline
        minRows={3}
        fullWidth
        required
        sx={{ mt: 2 }}
      />
      <FormControlLabel
        sx={{ mt: 1.5, alignItems: 'flex-start' }}
        control={(
          <Checkbox
            checked={form.acceptTerms}
            onChange={update('acceptTerms')}
            disabled={!isAvailable}
            inputProps={{ 'aria-describedby': 'terms-error' }}
            sx={{ mt: -0.75 }}
          />
        )}
        label={(
          <Typography variant="body2" sx={{ color: 'text.secondary', lineHeight: 1.6 }}>
            I will keep within the rate limits and keep the key private, and I agree that my name,
            e-mail and purpose are stored with the key so the CROssBAR team can contact me about it.
          </Typography>
        )}
      />
      {fieldError('acceptTerms') && (
        <FormHelperText id="terms-error" error sx={{ ml: 4 }}>{errors.acceptTerms}</FormHelperText>
      )}
      {submitError && (
        <Alert severity="error" sx={{ mt: 2, borderRadius: '12px' }} role="alert">
          {submitError}
        </Alert>
      )}
      <Button
        type="submit"
        variant="contained"
        disableElevation
        disabled={!isAvailable || isSubmitting}
        startIcon={isSubmitting ? <CircularProgress size={16} color="inherit" /> : <KeyRoundedIcon />}
        sx={{
          mt: 2.5,
          px: 3,
          py: 1.1,
          borderRadius: '12px',
          textTransform: 'none',
          fontWeight: 600,
          boxShadow: `0 10px 24px -12px ${alpha(theme.palette.primary.main, 0.8)}`,
        }}
      >
        {isSubmitting ? 'Issuing…' : 'Get my API key'}
      </Button>
    </Box>
  );
}
