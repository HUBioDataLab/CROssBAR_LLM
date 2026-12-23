import React, { useEffect, useMemo, useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Chip,
  Paper,
  Skeleton,
  Tab,
  Table,
  TableBody,
  TableCell,
  TableContainer,
  TableHead,
  TableRow,
  Tabs,
  Typography,
  alpha,
  useTheme,
} from '@mui/material';
import KeyRoundedIcon from '@mui/icons-material/KeyRounded';
import ArrowDownwardRoundedIcon from '@mui/icons-material/ArrowDownwardRounded';
import LockOutlinedIcon from '@mui/icons-material/LockOutlined';
import SpeedRoundedIcon from '@mui/icons-material/SpeedRounded';
import HubOutlinedIcon from '@mui/icons-material/HubOutlined';
import BlockRoundedIcon from '@mui/icons-material/BlockRounded';
import { API_BASE_URL, getKgApiInfo } from '../../services/api';
import ApiKeyForm from './ApiKeyForm';
import CodeBlock, { CopyButton, MONO_FONT } from './CodeBlock';
import { KEY_ENV_NAME, OPERATIONS, buildSnippets } from './snippets';

const BASE = API_BASE_URL.replace(/\/+$/, '');
const REST_BASE = `${BASE}/v1/kg`;
const MCP_URL = `${BASE}/mcp`;

const HERO_EXAMPLE = `$ BASE=${REST_BASE}
$ curl -H "Authorization: Bearer $${KEY_ENV_NAME}" \\
    "$BASE/entities/search?q=imatinib&limit=3"

{
  "query": "imatinib",
  "hits": [
    { "id": "drugbank:DB00619", "name": "Imatinib",
      "label": …, "labels": […], "score": … },
    …
  ]
}`;

const REVOKE_EXAMPLE = `curl -X DELETE -H "Authorization: Bearer $${KEY_ENV_NAME}" \\
  "${REST_BASE}/keys/current"`;

const STEPS = [
  { title: 'Get a key', body: 'Fill in the short form below. The key is issued at once and shown one time.' },
  { title: 'Connect', body: 'Call the REST routes from any language, or add the MCP server to your assistant or agent.' },
  { title: 'Query', body: 'Search entities, walk relationships, or run read-only Cypher against CROssBARv2.' },
];

/** "60/minute;1000/hour" → ["60 / minute", "1,000 / hour"] */
function splitRateLimit(rateLimit) {
  return rateLimit.split(';').filter(Boolean).map((part) => {
    const [count, period] = part.split('/');
    return `${Number(count).toLocaleString('en-US')} / ${period}`;
  });
}

function formatBytes(bytes) {
  const mib = bytes / (1024 * 1024);
  return mib >= 1 ? `${Number.isInteger(mib) ? mib : mib.toFixed(1)} MiB` : `${Math.round(bytes / 1024)} KiB`;
}

function scrollToSection(id) {
  document.getElementById(id)?.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

/**
 * Load GET /v1/kg/info. `info` stays null and `hasError` is set if the server
 * cannot be reached; `reload` tries again.
 */
function useKgApiInfo() {
  const [attempt, setAttempt] = useState(0);
  const [state, setState] = useState({ info: null, isLoading: true, hasError: false });
  useEffect(() => {
    let isActive = true;
    setState({ info: null, isLoading: true, hasError: false });
    getKgApiInfo()
      .then((info) => isActive && setState({ info, isLoading: false, hasError: false }))
      .catch(() => isActive && setState({ info: null, isLoading: false, hasError: true }));
    return () => { isActive = false; };
  }, [attempt]);
  return { ...state, reload: () => setAttempt((count) => count + 1) };
}

function Eyebrow({ children }) {
  return (
    <Typography sx={{
      fontFamily: MONO_FONT,
      fontSize: '0.72rem',
      fontWeight: 600,
      letterSpacing: '0.14em',
      textTransform: 'uppercase',
      color: 'primary.main',
      mb: 1.5,
    }}>
      {children}
    </Typography>
  );
}

function SectionTitle({ eyebrow, title, lede, id }) {
  return (
    <Box id={id} sx={{ scrollMarginTop: '88px', mb: 3.5, maxWidth: 720 }}>
      <Eyebrow>{eyebrow}</Eyebrow>
      <Typography variant="h4" component="h2" sx={{ fontWeight: 700, letterSpacing: '-0.025em', mb: lede ? 1.25 : 0 }}>
        {title}
      </Typography>
      {lede && (
        <Typography sx={{ color: 'text.secondary', lineHeight: 1.75, fontSize: '1.02rem' }}>{lede}</Typography>
      )}
    </Box>
  );
}

function EndpointRow({ kind, url, hint }) {
  const theme = useTheme();
  return (
    <Box sx={{
      display: 'grid',
      gridTemplateColumns: '64px 1fr auto',
      alignItems: 'center',
      gap: 1.5,
      py: 1.1,
      pl: 1.5,
      pr: 0.5,
      borderRadius: '12px',
      border: `1px solid ${alpha(theme.palette.divider, 0.9)}`,
      backgroundColor: alpha(theme.palette.background.paper, theme.palette.mode === 'dark' ? 0.5 : 0.85),
      backdropFilter: 'blur(6px)',
    }}>
      <Typography sx={{ fontFamily: MONO_FONT, fontSize: '0.7rem', fontWeight: 700, color: 'primary.main', letterSpacing: '0.08em' }}>
        {kind}
      </Typography>
      <Box sx={{ minWidth: 0 }}>
        <Typography sx={{ fontFamily: MONO_FONT, fontSize: '0.8rem', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          {url}
        </Typography>
        <Typography variant="caption" sx={{ color: 'text.secondary' }}>{hint}</Typography>
      </Box>
      <CopyButton text={url} label={`Copy ${kind} URL`} light={false} />
    </Box>
  );
}

function Hero() {
  const theme = useTheme();
  const isDark = theme.palette.mode === 'dark';
  return (
    <Box sx={{
      position: 'relative',
      display: 'grid',
      gridTemplateColumns: { xs: '1fr', lg: 'minmax(0, 1.05fr) minmax(0, 1fr)' },
      gap: { xs: 4, lg: 6 },
      alignItems: 'center',
      pt: { xs: 2, md: 5 },
      pb: { xs: 5, md: 7 },
      '&::before': {
        content: '""',
        position: 'absolute',
        inset: '-40px -10% auto auto',
        width: { xs: 260, md: 520 },
        height: { xs: 260, md: 520 },
        borderRadius: '50%',
        background: `radial-gradient(circle, ${alpha(theme.palette.primary.main, isDark ? 0.18 : 0.12)} 0%, transparent 65%)`,
        pointerEvents: 'none',
        zIndex: 0,
      },
    }}>
      <Box sx={{ position: 'relative', zIndex: 1, minWidth: 0 }}>
        <Eyebrow>For developers · REST &amp; MCP</Eyebrow>
        <Typography variant="h2" component="h1" sx={{
          fontWeight: 700,
          letterSpacing: '-0.035em',
          lineHeight: 1.05,
          fontSize: { xs: '2.3rem', sm: '3rem', md: '3.4rem' },
          mb: 2.5,
        }}>
          The CROssBARv2 graph,{' '}
          <Box component="span" sx={{ color: 'primary.main' }}>inside your own code.</Box>
        </Typography>
        <Typography sx={{ color: 'text.secondary', fontSize: '1.08rem', lineHeight: 1.75, mb: 3.5, maxWidth: 560 }}>
          Proteins, genes, drugs, diseases, pathways and the relationships between them, available to
          scripts, notebooks and AI agents. Use plain HTTP, or plug the graph into Claude, LangChain and
          other MCP clients as a set of tools.
        </Typography>
        <Box sx={{ display: 'grid', gap: 1.25, mb: 3.5, maxWidth: 560 }}>
          <EndpointRow kind="REST" url={REST_BASE} hint="JSON over HTTPS, bearer key" />
          <EndpointRow kind="MCP" url={MCP_URL} hint="Streamable HTTP, same key and limits" />
        </Box>
        <Box sx={{ display: 'flex', gap: 1.5, flexWrap: 'wrap' }}>
          <Button
            variant="contained"
            disableElevation
            startIcon={<KeyRoundedIcon />}
            onClick={() => scrollToSection('get-key')}
            sx={{ borderRadius: '12px', textTransform: 'none', fontWeight: 600, px: 2.75, py: 1.1 }}
          >
            Get an API key
          </Button>
          <Button
            variant="text"
            endIcon={<ArrowDownwardRoundedIcon />}
            onClick={() => scrollToSection('quickstart')}
            sx={{ borderRadius: '12px', textTransform: 'none', fontWeight: 600, px: 2 }}
          >
            Setup examples
          </Button>
        </Box>
      </Box>
      <Box sx={{
        position: 'relative',
        zIndex: 1,
        minWidth: 0,
        transform: { lg: 'rotate(-1.2deg)' },
        transition: 'transform 300ms cubic-bezier(0.16, 1, 0.3, 1)',
        '&:hover': { transform: { lg: 'rotate(0deg)' } },
      }}>
        <CodeBlock code={HERO_EXAMPLE} language="bash" title="terminal" />
      </Box>
    </Box>
  );
}

function Steps() {
  const theme = useTheme();
  return (
    <Box component="ol" sx={{
      listStyle: 'none',
      p: 0,
      m: 0,
      mb: { xs: 7, md: 9 },
      display: 'grid',
      gridTemplateColumns: { xs: '1fr', md: 'repeat(3, 1fr)' },
      borderTop: `1px solid ${theme.palette.divider}`,
    }}>
      {STEPS.map((step, index) => (
        <Box component="li" key={step.title} sx={{
          pt: 2.5,
          pb: { xs: 2.5, md: 0 },
          pr: { md: 4 },
          pl: { md: index === 0 ? 0 : 4 },
          borderLeft: { md: index === 0 ? 'none' : `1px solid ${theme.palette.divider}` },
          borderBottom: { xs: `1px solid ${theme.palette.divider}`, md: 'none' },
        }}>
          <Typography sx={{
            fontFamily: MONO_FONT,
            fontSize: '0.8rem',
            color: 'primary.main',
            fontWeight: 600,
            mb: 0.75,
          }}>
            {String(index + 1).padStart(2, '0')}
          </Typography>
          <Typography variant="h6" component="p" sx={{ fontWeight: 700, mb: 0.5 }}>{step.title}</Typography>
          <Typography variant="body2" sx={{ color: 'text.secondary', lineHeight: 1.7 }}>{step.body}</Typography>
        </Box>
      ))}
    </Box>
  );
}

function LimitsPanel({ info, isLoading }) {
  const theme = useTheme();
  const limits = info?.self_service_limits;
  const facts = info
    ? [
      { label: 'Rows per result', value: `up to ${info.max_rows.toLocaleString('en-US')}` },
      { label: 'Query time', value: `${info.query_timeout_seconds} s budget` },
      { label: 'Response size', value: formatBytes(info.max_response_bytes) },
    ]
    : [];
  return (
    <Box sx={{ display: 'grid', gridTemplateColumns: 'minmax(0, 1fr)', gap: 3, alignContent: 'start', minWidth: 0 }}>
      <Box>
        <Typography variant="overline" sx={{ color: 'text.secondary', letterSpacing: '0.12em' }}>
          Your key's limits
        </Typography>
        {isLoading && <Skeleton variant="rounded" height={88} sx={{ mt: 1, borderRadius: '12px' }} />}
        {!isLoading && !limits && (
          <Typography variant="body2" sx={{ mt: 1, color: 'text.secondary' }}>
            Shown here once the API server answers.
          </Typography>
        )}
        {limits && (
          <Box sx={{ mt: 1, display: 'flex', flexWrap: 'wrap', gap: 1 }}>
            {splitRateLimit(limits.rate_limit).map((item) => (
              <Chip key={item} label={item} icon={<SpeedRoundedIcon />} variant="outlined" sx={{ fontFamily: MONO_FONT, fontSize: '0.75rem' }} />
            ))}
            <Chip label={`${limits.max_concurrent} in flight`} variant="outlined" sx={{ fontFamily: MONO_FONT, fontSize: '0.75rem' }} />
          </Box>
        )}
        {facts.length > 0 && (
          <Box component="dl" sx={{ m: 0, mt: 2, display: 'grid', gridTemplateColumns: 'auto 1fr', columnGap: 2, rowGap: 0.75 }}>
            {facts.map((fact) => (
              <React.Fragment key={fact.label}>
                <Typography component="dt" variant="body2" sx={{ color: 'text.secondary' }}>{fact.label}</Typography>
                <Typography component="dd" variant="body2" sx={{ m: 0, fontWeight: 600 }}>{fact.value}</Typography>
              </React.Fragment>
            ))}
          </Box>
        )}
      </Box>
      <Box sx={{
        p: 2,
        borderRadius: '12px',
        backgroundColor: alpha(theme.palette.primary.main, theme.palette.mode === 'dark' ? 0.1 : 0.05),
        border: `1px solid ${alpha(theme.palette.primary.main, 0.2)}`,
      }}>
        <Typography variant="body2" sx={{ lineHeight: 1.7 }}>
          Self-service keys cover every read operation. The natural-language <code>ask</code> endpoint
          runs an LLM on our side, so it needs a key from the CROssBAR team.
        </Typography>
      </Box>
      <Box>
        <Typography variant="overline" sx={{ color: 'text.secondary', letterSpacing: '0.12em' }}>
          Done with a key? Revoke it
        </Typography>
        <Box sx={{ mt: 1 }}>
          <CodeBlock code={REVOKE_EXAMPLE} language="bash" title="revoke" />
        </Box>
      </Box>
    </Box>
  );
}

function GetKeySection({ info, isLoading, hasError, onRetry }) {
  const theme = useTheme();
  const isAvailable = Boolean(info?.self_service_enabled);
  const unavailableNotice = hasError ? (
    <Alert
      severity="warning"
      sx={{ mb: 2.5, borderRadius: '12px' }}
      action={<Button color="inherit" size="small" onClick={onRetry}>Retry</Button>}
    >
      Could not reach the API server to check whether keys can be issued.
    </Alert>
  ) : undefined;
  return (
    <Box component="section" sx={{ mb: { xs: 8, md: 10 } }}>
      <SectionTitle
        id="get-key"
        eyebrow="Step 01"
        title="Get an API key"
        lede="No account needed. Tell us who you are and what you are building, and the key is yours straight away."
      />
      <Box sx={{
        display: 'grid',
        gridTemplateColumns: { xs: '1fr', md: 'minmax(0, 1.35fr) minmax(0, 1fr)' },
        gap: { xs: 4, md: 5 },
      }}>
        <Paper elevation={0} sx={{
          minWidth: 0,
          p: { xs: 2.5, sm: 3.5 },
          borderRadius: '20px',
          border: `1px solid ${theme.palette.divider}`,
          boxShadow: theme.palette.mode === 'dark'
            ? '0 24px 60px -36px rgba(0,0,0,0.9)'
            : '0 24px 60px -36px rgba(15, 40, 80, 0.35)',
        }}>
          {isLoading
            ? <Skeleton variant="rounded" height={320} sx={{ borderRadius: '12px' }} />
            : <ApiKeyForm isAvailable={isAvailable} unavailableNotice={unavailableNotice} />}
        </Paper>
        <LimitsPanel info={info} isLoading={isLoading} />
      </Box>
    </Box>
  );
}

function QuickstartSection() {
  const snippets = useMemo(() => buildSnippets(BASE), []);
  const [active, setActive] = useState(snippets[0].id);
  const snippet = snippets.find((item) => item.id === active) || snippets[0];
  return (
    <Box component="section" sx={{ mb: { xs: 8, md: 10 } }}>
      <SectionTitle
        id="quickstart"
        eyebrow="Step 02"
        title="Connect your tools"
        lede={`Each example reads the key from the ${KEY_ENV_NAME} environment variable. REST and MCP share the same key, operations and limits, so pick whichever your stack speaks.`}
      />
      <Tabs
        value={active}
        onChange={(_, value) => setActive(value)}
        variant="scrollable"
        allowScrollButtonsMobile
        aria-label="Setup examples"
        sx={{
          mb: 2,
          minHeight: 40,
          '& .MuiTab-root': { textTransform: 'none', fontWeight: 600, minHeight: 40, px: 2 },
        }}
      >
        {snippets.map((item) => (
          <Tab key={item.id} value={item.id} label={item.label} id={`snippet-tab-${item.id}`} aria-controls="snippet-panel" />
        ))}
      </Tabs>
      <Box id="snippet-panel" role="tabpanel" aria-labelledby={`snippet-tab-${snippet.id}`} sx={{ minWidth: 0 }}>
        <Typography variant="body2" sx={{ color: 'text.secondary', mb: 1.5, lineHeight: 1.7 }}>
          {snippet.caption}
        </Typography>
        <CodeBlock code={snippet.code} language={snippet.language} title={snippet.label} maxHeight={520} />
      </Box>
    </Box>
  );
}

function OperationsSection({ info }) {
  const theme = useTheme();
  const monoCell = { fontFamily: MONO_FONT, fontSize: '0.78rem', whiteSpace: 'nowrap' };
  return (
    <Box component="section" sx={{ mb: { xs: 8, md: 10 } }}>
      <SectionTitle
        id="reference"
        eyebrow="Step 03"
        title="What you can call"
        lede={`REST paths are relative to ${REST_BASE}. MCP clients see the same operations as tools, with descriptions the model can read.`}
      />
      <TableContainer sx={{ borderRadius: '16px', border: `1px solid ${theme.palette.divider}` }}>
        <Table size="small" aria-label="Operations">
          <TableHead>
            <TableRow sx={{ '& th': { fontWeight: 700, py: 1.5, backgroundColor: alpha(theme.palette.primary.main, 0.04) } }}>
              <TableCell>What</TableCell>
              <TableCell>REST</TableCell>
              <TableCell>MCP tool</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {OPERATIONS.map((operation) => (
              <TableRow key={operation.tool} sx={{ '& td': { py: 1.5 }, '&:last-child td': { borderBottom: 0 } }}>
                <TableCell sx={{ minWidth: 220 }}>
                  {operation.what}
                  {operation.operatorOnly && (
                    <Chip
                      size="small"
                      label={info?.ask_enabled ? 'team keys only' : 'not enabled'}
                      sx={{ ml: 1, height: 20, fontSize: '0.68rem' }}
                    />
                  )}
                </TableCell>
                <TableCell sx={monoCell}>{operation.rest}</TableCell>
                <TableCell sx={{ ...monoCell, color: 'primary.main' }}>{operation.tool}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </TableContainer>
    </Box>
  );
}

const RULES = [
  {
    icon: <LockOutlinedIcon />,
    title: 'Read-only, always',
    body: 'Queries run in read transactions. Writes, LOAD CSV, SHOW and procedures beyond index lookups are refused before they reach the database.',
  },
  {
    icon: <HubOutlinedIcon />,
    title: 'Start from ids',
    body: 'Search for a name first, then walk from the node ids it returns. Indexed lookups stay well inside the time budget; label-wide scans do not.',
  },
  {
    icon: <SpeedRoundedIcon />,
    title: 'Back off on 429',
    body: 'Going over a limit returns 429 with a Retry-After header. Wait that long and retry; agents should do the same.',
  },
  {
    icon: <BlockRoundedIcon />,
    title: 'No embeddings in results',
    body: 'Embedding vectors are left out of node properties to keep responses small, unless a Cypher query returns one by name.',
  },
];

function RulesSection() {
  const theme = useTheme();
  return (
    <Box component="section" sx={{ mb: 6 }}>
      <SectionTitle id="rules" eyebrow="Good to know" title="How the API behaves" />
      <Box sx={{ display: 'grid', gridTemplateColumns: { xs: '1fr', sm: '1fr 1fr' }, gap: { xs: 3, md: 4 } }}>
        {RULES.map((rule) => (
          <Box key={rule.title} sx={{ display: 'flex', gap: 2 }}>
            <Box sx={{
              width: 40,
              height: 40,
              flexShrink: 0,
              borderRadius: '10px',
              display: 'grid',
              placeItems: 'center',
              color: 'primary.main',
              backgroundColor: alpha(theme.palette.primary.main, 0.1),
            }}>
              {rule.icon}
            </Box>
            <Box>
              <Typography sx={{ fontWeight: 700, mb: 0.5 }}>{rule.title}</Typography>
              <Typography variant="body2" sx={{ color: 'text.secondary', lineHeight: 1.7 }}>{rule.body}</Typography>
            </Box>
          </Box>
        ))}
      </Box>
    </Box>
  );
}

/** The "API & MCP" tab: what the programmatic API is, how to get a key, and how to connect. */
export default function Developers() {
  const { info, isLoading, hasError, reload } = useKgApiInfo();
  return (
    <Box sx={{ maxWidth: 1180, mx: 'auto', px: { xs: 2, sm: 3, md: 4 }, pb: 8 }}>
      <Hero />
      <Steps />
      <GetKeySection info={info} isLoading={isLoading} hasError={hasError} onRetry={reload} />
      <QuickstartSection />
      <OperationsSection info={info} />
      <RulesSection />
    </Box>
  );
}
