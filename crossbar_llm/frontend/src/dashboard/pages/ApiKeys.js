import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Card,
  CardContent,
  Chip,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  FormControlLabel,
  InputAdornment,
  Link,
  Skeleton,
  Switch,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  TextField,
  Typography,
} from '@mui/material';
import SearchIcon from '@mui/icons-material/Search';
import RefreshIcon from '@mui/icons-material/Refresh';
import { format, parseISO } from 'date-fns';
import { tz } from '@date-fns/tz';
import { getApiKeys, revokeApiKey } from '../services/api';

const DASHBOARD_TZ = tz('Europe/Istanbul');

const formatTime = (value) => format(parseISO(value), 'yyyy-MM-dd HH:mm', { in: DASHBOARD_TZ });

function describeError(error) {
  const status = error?.response?.status;
  if (status === 404) {
    return 'The API keys endpoint is not available. On the server, DASHBOARD_PROXY_SECRET must be set and the proxy must send it on the dashboard route.';
  }
  if (!error?.response) return 'Could not reach the server.';
  return error.response.data?.detail || `Request failed (${status}).`;
}

function Summary({ data, isLoading }) {
  const items = [
    { label: 'Active keys', value: data?.active_count },
    { label: 'All requests', value: data?.total_count },
    { label: 'Self-service issuing', value: data ? (data.self_service_enabled ? 'On' : 'Off') : undefined },
  ];
  return (
    <Box sx={{ display: 'grid', gap: 2, gridTemplateColumns: { xs: '1fr', sm: 'repeat(3, 1fr)' }, mb: 3 }}>
      {items.map((item) => (
        <Card key={item.label}>
          <CardContent sx={{ p: 2.5, '&:last-child': { pb: 2.5 } }}>
            <Typography variant="caption" color="text.secondary">{item.label}</Typography>
            {isLoading ? <Skeleton width={60} height={32} /> : (
              <Typography variant="h3" sx={{ mb: 0, lineHeight: 1.2 }}>{item.value ?? '—'}</Typography>
            )}
          </CardContent>
        </Card>
      ))}
    </Box>
  );
}

function RevokeDialog({ target, isBusy, onCancel, onConfirm }) {
  return (
    <Dialog open={Boolean(target)} onClose={isBusy ? undefined : onCancel} maxWidth="xs" fullWidth>
      <DialogTitle>Revoke this key?</DialogTitle>
      <DialogContent>
        <DialogContentText>
          {target && (
            <>
              Key <code>{target.key_id}</code> of {target.name} ({target.email}) stops working
              immediately. This cannot be undone; they can request a new key.
            </>
          )}
        </DialogContentText>
      </DialogContent>
      <DialogActions>
        <Button onClick={onCancel} disabled={isBusy}>Cancel</Button>
        <Button onClick={onConfirm} color="error" variant="contained" disabled={isBusy}>
          {isBusy ? 'Revoking…' : 'Revoke'}
        </Button>
      </DialogActions>
    </Dialog>
  );
}

/** Who asked for a self-service KG API key, why, and whether it is still active. */
export default function ApiKeys() {
  const [data, setData] = useState(null);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState('');
  const [showRevoked, setShowRevoked] = useState(true);
  const [search, setSearch] = useState('');
  const [target, setTarget] = useState(null);
  const [isRevoking, setIsRevoking] = useState(false);

  const load = useCallback(async () => {
    setIsLoading(true);
    setError('');
    try {
      setData(await getApiKeys(true));
    } catch (err) {
      setError(describeError(err));
    } finally {
      setIsLoading(false);
    }
  }, []);

  useEffect(() => { load(); }, [load]);

  const rows = useMemo(() => {
    const needle = search.trim().toLowerCase();
    return (data?.keys || [])
      .filter((key) => showRevoked || key.active)
      .filter((key) => !needle || [key.name, key.email, key.purpose, key.key_id]
        .some((field) => field.toLowerCase().includes(needle)));
  }, [data, search, showRevoked]);

  const handleRevoke = async () => {
    setIsRevoking(true);
    try {
      await revokeApiKey(target.key_id);
      setTarget(null);
      await load();
    } catch (err) {
      setTarget(null);
      setError(describeError(err));
    } finally {
      setIsRevoking(false);
    }
  };

  return (
    <Box>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 3, maxWidth: 760 }}>
        Requests from the public "API &amp; MCP" page. Each key was issued at once on the details
        below, which nobody verified; revoke any key that looks like abuse. Keys themselves are not
        stored, only their hashes.
      </Typography>

      <Summary data={data} isLoading={isLoading && !data} />

      {error && <Alert severity="error" sx={{ mb: 2 }}>{error}</Alert>}

      <Box sx={{ display: 'flex', gap: 2, alignItems: 'center', flexWrap: 'wrap', mb: 2 }}>
        <TextField
          size="small"
          placeholder="Search name, e-mail, purpose or key id"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          sx={{ minWidth: 320, flexGrow: 1, maxWidth: 480 }}
          InputProps={{ startAdornment: <InputAdornment position="start"><SearchIcon fontSize="small" /></InputAdornment> }}
          inputProps={{ 'aria-label': 'Search key requests' }}
        />
        <FormControlLabel
          control={<Switch checked={showRevoked} onChange={(event) => setShowRevoked(event.target.checked)} />}
          label="Show revoked"
        />
        <Button startIcon={<RefreshIcon />} onClick={load} disabled={isLoading}>Refresh</Button>
      </Box>

      <TableContainer component={Card}>
        <Table size="small" aria-label="API key requests">
          <TableHead>
            <TableRow>
              <TableCell>Requested</TableCell>
              <TableCell>Who</TableCell>
              <TableCell sx={{ minWidth: 280 }}>Purpose</TableCell>
              <TableCell>Key id</TableCell>
              <TableCell>Status</TableCell>
              <TableCell align="right" />
            </TableRow>
          </TableHead>
          <TableBody>
            {isLoading && !data && [0, 1, 2].map((row) => (
              <TableRow key={row}><TableCell colSpan={6}><Skeleton /></TableCell></TableRow>
            ))}
            {!isLoading && rows.length === 0 && (
              <TableRow>
                <TableCell colSpan={6} sx={{ py: 4, textAlign: 'center', color: 'text.secondary' }}>
                  {data?.total_count ? 'No requests match.' : 'No key requests yet.'}
                </TableCell>
              </TableRow>
            )}
            {rows.map((key) => (
              <TableRow key={key.key_id} hover sx={{ opacity: key.active ? 1 : 0.6, verticalAlign: 'top' }}>
                <TableCell sx={{ whiteSpace: 'nowrap' }}>{formatTime(key.created_at)}</TableCell>
                <TableCell>
                  <Typography variant="body2" sx={{ fontWeight: 600 }}>{key.name}</Typography>
                  <Link href={`mailto:${key.email}`} variant="body2" underline="hover">{key.email}</Link>
                </TableCell>
                <TableCell sx={{ whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>{key.purpose}</TableCell>
                <TableCell><code>{key.key_id}</code></TableCell>
                <TableCell sx={{ whiteSpace: 'nowrap' }}>
                  {key.active
                    ? <Chip size="small" color="success" label="Active" />
                    : <Chip size="small" label={`Revoked ${formatTime(key.revoked_at)}`} />}
                </TableCell>
                <TableCell align="right">
                  {key.active && (
                    <Button size="small" color="error" onClick={() => setTarget(key)}>Revoke</Button>
                  )}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </TableContainer>

      <RevokeDialog
        target={target}
        isBusy={isRevoking}
        onCancel={() => setTarget(null)}
        onConfirm={handleRevoke}
      />
    </Box>
  );
}
