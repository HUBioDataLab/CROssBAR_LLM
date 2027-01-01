import React, { useState, useEffect, useCallback, useRef } from 'react';
import {
  ThemeProvider,
  CssBaseline,
  Box,
  Container,
  Typography,
  Button,
  IconButton,
  Drawer,
  Dialog,
  DialogActions,
  DialogContent,
  DialogTitle,
  AppBar,
  Toolbar,
  Divider,
  useMediaQuery,
  Paper,
  Fade,
  Avatar,
  Tooltip,
  List,
  ListItem,
  ListItemIcon,
  ListItemText,
  ListItemButton,
  Collapse
} from '@mui/material';
import CloseIcon from '@mui/icons-material/Close';
import Brightness4Icon from '@mui/icons-material/Brightness4';
import Brightness7Icon from '@mui/icons-material/Brightness7';
import MenuIcon from '@mui/icons-material/Menu';
import InfoOutlinedIcon from '@mui/icons-material/InfoOutlined';
import SecurityOutlinedIcon from '@mui/icons-material/SecurityOutlined';
import ChatOutlinedIcon from '@mui/icons-material/ChatOutlined';
import HomeOutlinedIcon from '@mui/icons-material/HomeOutlined';
import ExpandMoreIcon from '@mui/icons-material/ExpandMore';
import ExpandLessIcon from '@mui/icons-material/ExpandLess';
import AddIcon from '@mui/icons-material/Add';
import TerminalRoundedIcon from '@mui/icons-material/TerminalRounded';
import { getTheme } from './theme';
import About from './components/About';
import Home from './components/Home';
import ChatLayout from './components/ChatLayout';
import Developers from './components/developers/Developers';
import TurnstileWidget from './components/TurnstileWidget';
import { createSession, deleteSession, getKgApiInfo, getSessionConfig } from './services/api';

const DEVELOPERS_TAB = 'developers';

/** Keep `#developers` in the address bar while that tab is open, so it can be shared. */
function syncDevelopersHash(tab) {
  const { pathname, search, hash } = window.location;
  const wanted = tab === DEVELOPERS_TAB ? `#${DEVELOPERS_TAB}` : '';
  if (hash !== wanted) {
    window.history.replaceState(window.history.state, '', `${pathname}${search}${wanted}`);
  }
}

/** A shared link to the developer page (…/#developers) opens it directly. */
function initialTab() {
  return window.location.hash === `#${DEVELOPERS_TAB}` ? DEVELOPERS_TAB : 'home';
}

function App() {
  const [tabValue, setTabValue] = useState(initialTab);
  // The API & MCP page exists only where the server has the API (KG_API_ENABLED).
  const [hasKgApi, setHasKgApi] = useState(false);
  const [queryResult, setQueryResult] = useState(null);
  const [executionResult, setExecutionResult] = useState(null);
  const [showAboutModal, setShowAboutModal] = useState(false);
  const [question, setQuestion] = useState('');
  const [provider, setProvider] = useState('');
  const [llmType, setLlmType] = useState('');
  const [drawerOpen, setDrawerOpen] = useState(false);
  const [drawerVisible, setDrawerVisible] = useState(false); // Default to false, will be updated in useEffect

  // Server-managed chat session (created lazily when the user opens the chat tab)
  const [sessionId, setSessionId] = useState(() => sessionStorage.getItem('crossbar_session_id'));
  const [sessionError, setSessionError] = useState(null);
  const [sessionChallenge, setSessionChallenge] = useState(null);
  const sessionRequestPending = useRef(false);
  const [conversationHistory, setConversationHistory] = useState([]);
  // Each item: { question, cypherQuery, response, followUpQuestions, timestamp }
  const [pendingFollowUp, setPendingFollowUp] = useState(null); // Triggers auto-run

  // Autocomplete tip expanded state
  const [autocompleteTipExpanded, setAutocompleteTipExpanded] = useState(false);

  const [mode, setMode] = useState(() => {
    const savedMode = localStorage.getItem('theme-mode');
    if (savedMode) {
      return savedMode;
    }
    return window.matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
  });

  const theme = React.useMemo(() => getTheme(mode), [mode]);
  const isMobile = useMediaQuery(theme.breakpoints.down('md'));

  // Update drawer visibility based on screen size
  useEffect(() => {
    setDrawerVisible(!isMobile);
  }, [isMobile]);

  useEffect(() => {
    const mediaQuery = window.matchMedia('(prefers-color-scheme: dark)');
    const handleChange = (e) => {
      if (!localStorage.getItem('theme-mode')) {
        setMode(e.matches ? 'dark' : 'light');
      }
    };
    mediaQuery.addListener(handleChange);
    return () => mediaQuery.removeListener(handleChange);
  }, []);

  useEffect(() => {
    const navigationType = performance.getEntriesByType('navigation')[0].type;

    const opensDevelopers = initialTab() === DEVELOPERS_TAB;

    if (!opensDevelopers && (navigationType === 'navigate' || navigationType === 'reload') && !localStorage.getItem('hasVisited')) {
      setShowAboutModal(true);
      localStorage.setItem('hasVisited', 'true');
    }

    // Otherwise the app always opens on the home tab.
    setTabValue(initialTab());

    // Check if there's a prefilled query from the home page
    const prefillQuery = localStorage.getItem('prefillQuery');
    if (prefillQuery) {
      setQuestion(prefillQuery);
      localStorage.removeItem('prefillQuery');
    }
  }, []);

  useEffect(() => {
    const closeDevelopers = () => {
      setTabValue((tab) => (tab === DEVELOPERS_TAB ? 'home' : tab));
      syncDevelopersHash('home');
    };
    getKgApiInfo()
      .then(() => setHasKgApi(true))
      .catch(closeDevelopers);
  }, []);

  const handleTabChange = (event, newValue) => {
    setTabValue(newValue);
    syncDevelopersHash(newValue);
    setQueryResult(null);
    setExecutionResult(null);
    setDrawerOpen(false);

    // Reset question field when changing tabs
    setQuestion('');

    // Check if there's a prefilled query when switching to the query tab
    if (newValue === 'query') {
      const prefillQuery = localStorage.getItem('prefillQuery');
      if (prefillQuery) {
        setQuestion(prefillQuery);
        localStorage.removeItem('prefillQuery');
      }
    }
  };

  const handleCloseModal = () => {
    setShowAboutModal(false);
  };

  const toggleColorMode = () => {
    const newMode = mode === 'light' ? 'dark' : 'light';
    setMode(newMode);
    localStorage.setItem('theme-mode', newMode);
  };

  const toggleDrawer = () => {
    setDrawerOpen(!drawerOpen);
  };

  const toggleDrawerVisibility = () => {
    setDrawerVisible(!drawerVisible);
  };

  // Add a new turn to conversation history
  const addConversationTurn = useCallback((turn) => {
    setConversationHistory(prev => {
      const newHistory = [...prev, {
        ...turn,
        timestamp: new Date().toISOString()
      }];
      // Keep only last 10 turns (matching backend)
      if (newHistory.length > 10) {
        return newHistory.slice(-10);
      }
      return newHistory;
    });
  }, []);

  // Create a fresh server-side chat session and persist it to sessionStorage.
  const createNewSession = useCallback(async (turnstileToken) => {
    if (sessionRequestPending.current) return null;
    sessionRequestPending.current = true;
    setSessionError(null);
    try {
      if (!turnstileToken) {
        const config = await getSessionConfig();
        if (config.turnstile_enabled) {
          if (!config.turnstile_site_key || !config.turnstile_action) {
            throw new Error('Missing browser verification configuration.');
          }
          setSessionChallenge(config);
          return null;
        }
      }

      const data = await createSession(turnstileToken);
      sessionStorage.setItem('crossbar_session_id', data.session_id);
      setSessionId(data.session_id);
      setSessionChallenge(null);
      return data.session_id;
    } catch (err) {
      const detail = err?.response?.data?.detail;
      setSessionChallenge(null);
      setSessionError(
        typeof detail === 'string'
          ? detail
          : 'Could not start a chat session. Please try again.'
      );
      return null;
    } finally {
      sessionRequestPending.current = false;
    }
  }, []);

  const handleVerificationError = useCallback(() => {
    if (sessionRequestPending.current) return;
    setSessionChallenge(null);
    setSessionError('Browser verification could not be completed. Try again to start a chat.');
  }, []);

  // Ensure a session exists before chatting (reuses a stored one if still valid).
  const ensureSession = useCallback(async () => {
    const stored = sessionStorage.getItem('crossbar_session_id');
    if (stored) {
      setSessionId(prev => prev ?? stored);
      return stored;
    }
    return createNewSession();
  }, [createNewSession]);

  // Start a new conversation: clear state, drop the previous session, create a new one.
  const startNewConversation = useCallback(async () => {
    setConversationHistory([]);
    setQueryResult(null);
    setExecutionResult(null);
    setQuestion('');
    const prevId = sessionStorage.getItem('crossbar_session_id');
    if (prevId) {
      try { await deleteSession(prevId); } catch { /* session may already be expired */ }
    }
    sessionStorage.removeItem('crossbar_session_id');
    setSessionId(null);
    await createNewSession();
  }, [createNewSession]);

  // Lazily create a session when the user opens the chat tab.
  useEffect(() => {
    if (tabValue === 'query') {
      ensureSession();
    }
  }, [tabValue, ensureSession]);

  const renderTabContent = () => {
    switch(tabValue) {
      case 'home':
        return (
          <Fade in={true} timeout={500}>
            <Box>
              <Home handleTabChange={handleTabChange} hasKgApi={hasKgApi} />
            </Box>
          </Fade>
        );
      case 'query':
        return (
          <ChatLayout
            provider={provider}
            setProvider={setProvider}
            llmType={llmType}
            setLlmType={setLlmType}
            sessionId={sessionId}
            sessionError={sessionError}
            retrySession={ensureSession}
            conversationHistory={conversationHistory}
            addConversationTurn={addConversationTurn}
            startNewConversation={startNewConversation}
            question={question}
            setQuestion={setQuestion}
            queryResult={queryResult}
            setQueryResult={setQueryResult}
            executionResult={executionResult}
            setExecutionResult={setExecutionResult}
            pendingFollowUp={pendingFollowUp}
            setPendingFollowUp={setPendingFollowUp}
            drawerVisible={drawerVisible}
            onToggleDrawerVisibility={toggleDrawerVisibility}
          />
        );
      case 'about':
        return (
          <Fade in={true} timeout={500}>
            <Box>
              <About />
            </Box>
          </Fade>
        );
      case DEVELOPERS_TAB:
        return hasKgApi && (
          <Fade in={true} timeout={500}>
            <Box>
              <Developers />
            </Box>
          </Fade>
        );
      default:
        return null;
    }
  };

  const drawer = (
    <Box sx={{ width: 280, height: '100%', display: 'flex', flexDirection: 'column' }}>
      <Box sx={{
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
        py: 2,
        borderBottom: theme => `1px solid ${theme.palette.divider}`
      }}>
        <Typography variant="h6" sx={{
          fontWeight: 600,
          fontFamily: "'Poppins', 'Roboto', sans-serif",
          background: mode === 'dark'
            ? 'linear-gradient(90deg, #64B5F6 0%, #B39DDB 100%)'
            : 'linear-gradient(90deg, #0071e3 0%, #5e5ce6 100%)',
          WebkitBackgroundClip: 'text',
          WebkitTextFillColor: 'transparent',
          letterSpacing: '-0.01em'
        }}>
          CROssBAR-LLM
        </Typography>
      </Box>

      <Box sx={{ flexGrow: 1, px: 2, pt: 1.5, overflowY: 'auto' }}>
        <List sx={{ p: 0, mt: 0 }}>
          <ListItem disablePadding sx={{ mt: 0 }}>
            <ListItemButton
              onClick={() => handleTabChange(null, 'home')}
              selected={tabValue === 'home'}
              sx={{
                borderRadius: '12px',
                py: 1.5,
                '&.Mui-selected': {
                  backgroundColor: theme => theme.palette.mode === 'dark'
                    ? 'rgba(100, 181, 246, 0.15)'
                    : 'rgba(0, 113, 227, 0.08)',
                  '&:hover': {
                    backgroundColor: theme => theme.palette.mode === 'dark'
                      ? 'rgba(100, 181, 246, 0.2)'
                      : 'rgba(0, 113, 227, 0.12)',
                  }
                }
              }}
            >
              <ListItemIcon sx={{
                minWidth: 40,
                color: tabValue === 'home'
                  ? (theme.palette.mode === 'dark' ? '#64B5F6' : '#0071e3')
                  : 'inherit'
              }}>
                <HomeOutlinedIcon />
              </ListItemIcon>
              <ListItemText
                primary="Home"
                primaryTypographyProps={{
                  fontWeight: tabValue === 'home' ? 600 : 400,
                  fontFamily: "'Poppins', 'Roboto', sans-serif",
                  color: tabValue === 'home'
                    ? (theme.palette.mode === 'dark' ? '#64B5F6' : '#0071e3')
                    : 'inherit'
                }}
              />
            </ListItemButton>
          </ListItem>

          <ListItem disablePadding sx={{ mb: 1, flexDirection: 'column', alignItems: 'stretch' }}>
            <ListItemButton
              onClick={() => handleTabChange(null, 'query')}
              selected={tabValue === 'query'}
              sx={{
                borderRadius: '12px',
                py: 1.5,
                '&.Mui-selected': {
                  backgroundColor: theme => theme.palette.mode === 'dark'
                    ? 'rgba(100, 181, 246, 0.15)'
                    : 'rgba(0, 113, 227, 0.08)',
                  '&:hover': {
                    backgroundColor: theme => theme.palette.mode === 'dark'
                      ? 'rgba(100, 181, 246, 0.2)'
                      : 'rgba(0, 113, 227, 0.12)',
                  }
                }
              }}
            >
              <ListItemIcon sx={{
                minWidth: 40,
                color: tabValue === 'query'
                  ? (theme.palette.mode === 'dark' ? '#64B5F6' : '#0071e3')
                  : 'inherit'
              }}>
                <ChatOutlinedIcon />
              </ListItemIcon>
              <ListItemText
                primary="CROssBAR Chat"
                primaryTypographyProps={{
                  fontWeight: tabValue === 'query' ? 600 : 400,
                  fontFamily: "'Poppins', 'Roboto', sans-serif",
                  color: tabValue === 'query'
                    ? (theme.palette.mode === 'dark' ? '#64B5F6' : '#0071e3')
                    : 'inherit'
                }}
              />
            </ListItemButton>
            <Button
              size="small"
              startIcon={<AddIcon sx={{ fontSize: '1rem' }} />}
              onClick={() => {
                setTabValue('query');
                startNewConversation();
                setDrawerOpen(false);
              }}
              sx={{
                mt: 0.5,
                ml: 5,
                textTransform: 'none',
                fontSize: '0.75rem',
                color: 'text.secondary',
                justifyContent: 'flex-start',
                minHeight: 32,
              }}
            >
              New chat
            </Button>
          </ListItem>

          <ListItem disablePadding>
            <ListItemButton
              onClick={() => handleTabChange(null, 'about')}
              selected={tabValue === 'about'}
              sx={{
                borderRadius: '12px',
                py: 1.5,
                '&.Mui-selected': {
                  backgroundColor: theme => theme.palette.mode === 'dark'
                    ? 'rgba(100, 181, 246, 0.15)'
                    : 'rgba(0, 113, 227, 0.08)',
                  '&:hover': {
                    backgroundColor: theme => theme.palette.mode === 'dark'
                      ? 'rgba(100, 181, 246, 0.2)'
                      : 'rgba(0, 113, 227, 0.12)',
                  }
                }
              }}
            >
              <ListItemIcon sx={{
                minWidth: 40,
                color: tabValue === 'about'
                  ? (theme.palette.mode === 'dark' ? '#64B5F6' : '#0071e3')
                  : 'inherit'
              }}>
                <InfoOutlinedIcon />
              </ListItemIcon>
              <ListItemText
                primary="How to use"
                primaryTypographyProps={{
                  fontWeight: tabValue === 'about' ? 600 : 400,
                  fontFamily: "'Poppins', 'Roboto', sans-serif",
                  color: tabValue === 'about'
                    ? (theme.palette.mode === 'dark' ? '#64B5F6' : '#0071e3')
                    : 'inherit'
                }}
              />
            </ListItemButton>
          </ListItem>

          {hasKgApi && (
            <ListItem disablePadding>
              <ListItemButton
                onClick={() => handleTabChange(null, DEVELOPERS_TAB)}
                selected={tabValue === DEVELOPERS_TAB}
                sx={{
                  borderRadius: '12px',
                  py: 1.5,
                  '&.Mui-selected': {
                    backgroundColor: theme => theme.palette.mode === 'dark'
                      ? 'rgba(100, 181, 246, 0.15)'
                      : 'rgba(0, 113, 227, 0.08)',
                    '&:hover': {
                      backgroundColor: theme => theme.palette.mode === 'dark'
                        ? 'rgba(100, 181, 246, 0.2)'
                        : 'rgba(0, 113, 227, 0.12)',
                    }
                  }
                }}
              >
                <ListItemIcon sx={{
                  minWidth: 40,
                  color: tabValue === DEVELOPERS_TAB
                    ? (theme.palette.mode === 'dark' ? '#64B5F6' : '#0071e3')
                    : 'inherit'
                }}>
                  <TerminalRoundedIcon />
                </ListItemIcon>
                <ListItemText
                  primary="API & MCP"
                  secondary="Use the graph from code"
                  primaryTypographyProps={{
                    fontWeight: tabValue === DEVELOPERS_TAB ? 600 : 400,
                    fontFamily: "'Poppins', 'Roboto', sans-serif",
                    color: tabValue === DEVELOPERS_TAB
                      ? (theme.palette.mode === 'dark' ? '#64B5F6' : '#0071e3')
                      : 'inherit'
                  }}
                  secondaryTypographyProps={{ fontSize: '0.72rem' }}
                />
              </ListItemButton>
            </ListItem>
          )}
        </List>
      </Box>

      {/* Bottom Section with Tips and Info */}
      <Box sx={{
        p: 2,
        borderTop: theme => `1px solid ${theme.palette.divider}`,
        display: 'flex',
        flexDirection: 'column',
        gap: 1.5,
      }}>
        {/* Autocomplete Tip - Expandable */}
        <Box sx={{
          borderRadius: '10px',
          backgroundColor: theme => theme.palette.mode === 'dark'
            ? 'rgba(100, 181, 246, 0.08)'
            : 'rgba(0, 113, 227, 0.04)',
          border: theme => `1px solid ${theme.palette.mode === 'dark'
            ? 'rgba(100, 181, 246, 0.15)'
            : 'rgba(0, 113, 227, 0.1)'}`,
          overflow: 'hidden',
        }}>
          {/* Clickable Header */}
          <Box
            onClick={() => setAutocompleteTipExpanded(!autocompleteTipExpanded)}
            sx={{
              p: 1.5,
              cursor: 'pointer',
              display: 'flex',
              alignItems: 'center',
              justifyContent: 'space-between',
              '&:hover': {
                backgroundColor: mode === 'dark'
                  ? 'rgba(100, 181, 246, 0.12)'
                  : 'rgba(0, 113, 227, 0.06)',
              },
              transition: 'background-color 0.2s ease',
            }}
          >
            <Typography variant="caption" sx={{
              color: 'text.secondary',
              lineHeight: 1.5,
              fontFamily: "'Poppins', 'Roboto', sans-serif",
              flex: 1,
            }}>
              <strong style={{ color: mode === 'dark' ? '#64B5F6' : '#0071e3' }}>
                {autocompleteTipExpanded ? 'Entity Autocomplete Available' : 'Tip:'}
              </strong>{' '}
              {!autocompleteTipExpanded && (
                <>
                  Type <code style={{
                    backgroundColor: mode === 'dark' ? 'rgba(100, 181, 246, 0.2)' : 'rgba(0, 113, 227, 0.1)',
                    padding: '2px 5px',
                    borderRadius: '4px',
                    fontSize: '0.75rem',
                  }}>@</code> followed by an entity name enables autocomplete suggestions, ensuring accurate entity names and improved search results.
                </>
              )}
              {autocompleteTipExpanded && (
                <span style={{ opacity: 0.7 }}>(click to collapse)</span>
              )}
            </Typography>
            {autocompleteTipExpanded ? (
              <ExpandLessIcon sx={{ fontSize: 18, color: mode === 'dark' ? '#64B5F6' : '#0071e3', ml: 1 }} />
            ) : (
              <ExpandMoreIcon sx={{ fontSize: 18, color: mode === 'dark' ? '#64B5F6' : '#0071e3', ml: 1 }} />
            )}
          </Box>

          {/* Expanded Content */}
          <Collapse in={autocompleteTipExpanded}>
            <Box sx={{
              px: 1.5,
              pb: 1.5,
              borderTop: `1px solid ${mode === 'dark' ? 'rgba(100, 181, 246, 0.15)' : 'rgba(0, 113, 227, 0.1)'}`,
            }}>
              <Typography variant="caption" sx={{
                color: 'text.secondary',
                display: 'block',
                lineHeight: 1.6,
                fontFamily: "'Poppins', 'Roboto', sans-serif",
                mt: 1.5,
                mb: 1,
              }}>
                Type <code style={{
                  backgroundColor: mode === 'dark' ? 'rgba(100, 181, 246, 0.2)' : 'rgba(0, 113, 227, 0.1)',
                  padding: '2px 5px',
                  borderRadius: '4px',
                  fontSize: '0.75rem',
                }}>@</code> followed by at least 3 characters to search for biomedical entities.
              </Typography>

              <Typography variant="caption" sx={{
                color: mode === 'dark' ? '#64B5F6' : '#0071e3',
                display: 'block',
                fontWeight: 600,
                fontFamily: "'Poppins', 'Roboto', sans-serif",
                mb: 0.75,
              }}>
                How to use autocomplete:
              </Typography>

              <Box component="ul" sx={{
                m: 0,
                pl: 2,
                '& li': {
                  mb: 0.5,
                  fontSize: '0.7rem',
                  color: 'text.secondary',
                  fontFamily: "'Poppins', 'Roboto', sans-serif",
                  lineHeight: 1.5,
                }
              }}>
                <li>Type <strong>@</strong> symbol followed by the entity name you're looking for.</li>
                <li>After typing at least 3 characters, a dropdown menu will appear with matching entities.</li>
                <li>Use <strong>arrow keys</strong> to navigate the suggestions, <strong>Enter</strong> or <strong>Tab</strong> to select.</li>
                <li>You can also <strong>click</strong> on a suggestion to select it.</li>
                <li>Available entity types include: <em>genes, proteins, diseases, drugs, pathways</em> and more.</li>
              </Box>
            </Box>
          </Collapse>
        </Box>

        {/* Privacy Notice */}
        <Box sx={{
          p: 1.5,
          borderRadius: '10px',
          backgroundColor: theme => theme.palette.mode === 'dark'
            ? 'rgba(255, 255, 255, 0.03)'
            : 'rgba(0, 0, 0, 0.02)',
        }}>
          <Typography variant="caption" sx={{
            color: 'text.secondary',
            display: 'block',
            lineHeight: 1.5,
            fontSize: '0.65rem',
            fontFamily: "'Poppins', 'Roboto', sans-serif"
          }}>
            CROssBAR-LLM stores user queries and responses for service improvement and removes identifiable information 
            after the session ends. Data collected by CROssBAR-LLM is not used for model training. When external 
            services are enabled, relevant queries may be transmitted to these providers and processed in accordance 
            with their respective terms of service and privacy policies.
          </Typography>
        </Box>

        {/* Disclaimer */}
        <Typography
          component="ul"
          variant="caption"
          sx={{
            color: 'text.secondary',
            textAlign: 'left',
            lineHeight: 1.5,
            fontFamily: "'Poppins', 'Roboto', sans-serif",
            pl: 2,
            m: 0,
            '& li': { mb: 0.25 }
          }}
        >
          <li>CROssBAR-LLM can make mistakes. If results seem wrong, try rephrasing or switch models.</li>
          <li>When CROssBAR cannot generate an answer from the provided inputs, the response may rely on the selected LLM&apos;s internal knowledge.</li>
        </Typography>

        {/* Version */}
        <Typography variant="caption" sx={{
          color: 'text.secondary',
          textAlign: 'center',
          fontFamily: "'Poppins', 'Roboto', sans-serif",
          mt: 0.5,
        }}>
          CROssBAR-LLM v1.0
        </Typography>
      </Box>
    </Box>
  );

  return (
    <ThemeProvider theme={theme}>
      <Dialog
        open={tabValue === 'query' && Boolean(sessionChallenge)}
        onClose={handleVerificationError}
        aria-labelledby="chat-verification-title"
      >
        <DialogTitle id="chat-verification-title">Verify to start a chat</DialogTitle>
        <DialogContent>
          {sessionChallenge && tabValue === 'query' && (
            <TurnstileWidget
              siteKey={sessionChallenge.turnstile_site_key}
              action={sessionChallenge.turnstile_action}
              onVerify={createNewSession}
              onError={handleVerificationError}
            />
          )}
        </DialogContent>
        <DialogActions>
          <Button onClick={handleVerificationError}>Cancel</Button>
        </DialogActions>
      </Dialog>
      <CssBaseline />
      <Box sx={{
        display: 'flex',
        minHeight: '100vh',
        background: theme => theme.palette.mode === 'dark'
          ? 'linear-gradient(135deg, #1c1c1e 0%, #2c2c2e 100%)'
          : 'linear-gradient(135deg, #f5f5f7 0%, #ffffff 100%)'
      }}>
        <AppBar
          position="fixed"
          elevation={0}
          sx={{
            zIndex: (theme) => theme.zIndex.drawer + 1,
            borderBottom: theme => `1px solid ${theme.palette.divider}`,
            width: '100%'
          }}
        >
          <Toolbar sx={{ justifyContent: 'space-between' }}>
            <Box sx={{ display: 'flex', alignItems: 'center' }}>
              <Box sx={{
                display: 'flex',
                alignItems: 'center',
                backgroundColor: theme => theme.palette.mode === 'dark'
                  ? 'rgba(100, 181, 246, 0.1)'
                  : 'rgba(0, 113, 227, 0.05)',
                borderRadius: '12px',
                px: 2,
                py: 0.5,
                cursor: 'pointer',
                '&:hover': {
                  backgroundColor: theme => theme.palette.mode === 'dark'
                    ? 'rgba(100, 181, 246, 0.15)'
                    : 'rgba(0, 113, 227, 0.1)',
                }
              }}
              onClick={() => handleTabChange(null, 'home')}>
                <Typography variant="h6" noWrap component="div" sx={{
                  fontWeight: 700,
                  display: { xs: 'none', sm: 'block' },
                  background: mode === 'dark'
                    ? 'linear-gradient(90deg, #64B5F6 0%, #B39DDB 100%)'
                    : 'linear-gradient(90deg, #0071e3 0%, #5e5ce6 100%)',
                  WebkitBackgroundClip: 'text',
                  WebkitTextFillColor: 'transparent',
                  letterSpacing: '-0.01em'
                }}>
                  CROssBAR-LLM
                </Typography>
              </Box>
            </Box>

            <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
              <Tooltip title={mode === 'light' ? 'Switch to dark mode' : 'Switch to light mode'}>
                <IconButton
                  onClick={toggleColorMode}
                  color="inherit"
                  sx={{
                    backgroundColor: theme => theme.palette.mode === 'dark'
                      ? 'rgba(255, 255, 255, 0.05)'
                      : 'rgba(0, 113, 227, 0.08)',
                    backdropFilter: 'blur(10px)',
                    border: theme => `1px solid ${theme.palette.mode === 'dark'
                      ? 'rgba(255, 255, 255, 0.1)'
                      : 'rgba(0, 113, 227, 0.15)'}`,
                    '&:hover': {
                      backgroundColor: theme => theme.palette.mode === 'dark'
                        ? 'rgba(255, 255, 255, 0.1)'
                        : 'rgba(0, 113, 227, 0.12)',
                    },
                    color: theme => theme.palette.mode === 'dark'
                      ? 'inherit'
                      : 'rgba(0, 113, 227, 0.8)'
                  }}
                >
                  {mode === 'light' ? <Brightness4Icon /> : <Brightness7Icon />}
                </IconButton>
              </Tooltip>
            </Box>
          </Toolbar>
        </AppBar>

        {drawerVisible && (
          <Drawer
            variant="permanent"
            open={true}
            sx={{
              width: 280,
              flexShrink: 0,
              [`& .MuiDrawer-paper`]: {
                width: 280,
                boxSizing: 'border-box',
                border: 'none',
                background: theme => theme.palette.mode === 'dark'
                  ? 'rgba(28, 28, 30, 0.8)'
                  : 'rgba(255, 255, 255, 0.8)',
                backdropFilter: 'blur(10px)',
              }
            }}
          >
            {drawer}
          </Drawer>
        )}

        {/* Conditionally render based on tab - ChatLayout uses full height */}
        {tabValue === 'query' ? (
          <Box
            component="main"
            sx={{
              flexGrow: 1,
              width: { xs: '100%', md: drawerVisible ? `calc(100% - 280px)` : '100%' },
              display: 'flex',
              flexDirection: 'column',
              transition: 'all 0.3s ease-in-out',
              overflow: 'hidden',
            }}
          >
            {renderTabContent()}
            {showAboutModal && <About onClose={handleCloseModal} />}
          </Box>
        ) : (
          <Box
            component="main"
            sx={{
              flexGrow: 1,
              p: 3,
              width: { xs: '100%', md: drawerVisible ? `calc(100% - 280px)` : '100%' },
              mt: 6,
              mb: 4,
              maxWidth: drawerVisible ? '1200px' : '1480px',
              mx: 'auto',
              display: 'flex',
              flexDirection: 'column',
              transition: 'all 0.3s ease-in-out'
            }}
          >
            <Box sx={{ flexGrow: 1 }}>
              {renderTabContent()}

              {showAboutModal && (
                <About onClose={handleCloseModal} />
              )}
            </Box>

            {/* Privacy Banner */}
            <Paper
              elevation={0}
              sx={{
                mt: 4,
                p: 2,
                backgroundColor: theme => theme.palette.mode === 'dark'
                  ? 'rgba(100, 181, 246, 0.08)'
                  : 'rgba(0, 113, 227, 0.04)',
                borderRadius: '12px',
                border: theme => `1px solid ${theme.palette.mode === 'dark'
                  ? 'rgba(100, 181, 246, 0.2)'
                  : 'rgba(0, 113, 227, 0.1)'}`,
                display: 'flex',
                alignItems: 'flex-start',
                gap: 1.5
              }}
            >
              <SecurityOutlinedIcon
                sx={{
                  fontSize: 20,
                  color: theme => theme.palette.mode === 'dark' ? '#64B5F6' : '#0071e3',
                  mt: 0.25,
                  flexShrink: 0
                }}
              />
              <Typography
                variant="caption"
                sx={{
                  color: 'text.secondary',
                  lineHeight: 1.6,
                  fontFamily: "'Poppins', 'Roboto', sans-serif"
                }}
              >
                CROssBAR-LLM stores user queries and responses for service improvement and removes identifiable 
                information after the session ends. Data collected by CROssBAR-LLM is not used for model training. 
                When external services are enabled, relevant queries may be transmitted to these providers and 
                processed in accordance with their respective terms of service and privacy policies.
              </Typography>
            </Paper>

            <Box sx={{
              mt: 2,
              pt: 2,
              borderTop: theme => `1px solid ${theme.palette.divider}`,
              display: 'flex',
              justifyContent: 'space-between',
              alignItems: 'center'
            }}>
              <Typography variant="caption" sx={{ color: 'text.secondary' }}>
                © {new Date().getFullYear()} CROssBAR
              </Typography>
              <Typography variant="caption" sx={{ color: 'text.secondary' }}>
                <a href="https://www.flaticon.com/free-icons/chatbot" title="chatbot icons" style={{ color: 'inherit', textDecoration: 'none' }}>
                  Chatbot icons created by rukanicon - Flaticon
                </a>
              </Typography>
            </Box>
          </Box>
        )}
      </Box>
    </ThemeProvider>
  );
}

export default App;
