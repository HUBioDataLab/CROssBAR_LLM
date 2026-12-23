import React, { useEffect, useRef, useState } from 'react';
import { Box, IconButton, Tooltip, Typography } from '@mui/material';
import ContentCopyRoundedIcon from '@mui/icons-material/ContentCopyRounded';
import CheckRoundedIcon from '@mui/icons-material/CheckRounded';
import { Prism as SyntaxHighlighter } from 'react-syntax-highlighter';
import { oneDark } from 'react-syntax-highlighter/dist/esm/styles/prism';

export const MONO_FONT = '"JetBrains Mono", "SF Mono", "Fira Code", Menlo, Consolas, monospace';

/** Ink surface shared by every code panel, in both themes: code reads as a terminal. */
export const INK = {
  surface: '#0f1622',
  edge: 'rgba(148, 178, 222, 0.14)',
  bar: '#141d2c',
  muted: '#7d8aa3',
};

const COPIED_RESET_MS = 1600;

/**
 * Copy text to the clipboard and report success for a short moment.
 * @returns {[boolean, (text: string) => Promise<void>]}
 */
export function useCopy() {
  const [status, setStatus] = useState('idle');
  const timer = useRef(null);

  useEffect(() => () => clearTimeout(timer.current), []);

  const copy = async (text) => {
    let next = 'copied';
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      next = 'failed';
    }
    setStatus(next);
    clearTimeout(timer.current);
    timer.current = setTimeout(() => setStatus('idle'), COPIED_RESET_MS);
  };

  return [status, copy];
}

const COPY_FEEDBACK = { copied: 'Copied', failed: 'Copy failed: select the text and copy it by hand' };

export function CopyButton({ text, label = 'Copy', light = true }) {
  const [status, copy] = useCopy();
  const feedback = COPY_FEEDBACK[status];
  return (
    <Tooltip title={feedback || label} placement="left" open={feedback ? true : undefined}>
      <IconButton
        size="small"
        aria-label={feedback || label}
        onClick={() => copy(text)}
        sx={{
          color: light ? INK.muted : 'text.secondary',
          transition: 'color 150ms ease, transform 150ms ease',
          '&:hover': { color: light ? '#e6edf7' : 'text.primary' },
          '&:active': { transform: 'scale(0.92)' },
        }}
      >
        {status === 'copied'
          ? <CheckRoundedIcon fontSize="small" sx={{ color: '#4ade80' }} />
          : <ContentCopyRoundedIcon fontSize="small" />}
      </IconButton>
    </Tooltip>
  );
}

/**
 * A dark code panel with a title bar and a copy button.
 * @param {{ code: string, language?: string, title?: string, maxHeight?: number }} props
 */
export default function CodeBlock({ code, language = 'bash', title, maxHeight }) {
  return (
    <Box sx={{
      borderRadius: '14px',
      overflow: 'hidden',
      backgroundColor: INK.surface,
      border: `1px solid ${INK.edge}`,
      boxShadow: '0 18px 40px -24px rgba(8, 20, 45, 0.55)',
    }}>
      <Box sx={{
        display: 'flex',
        alignItems: 'center',
        gap: 1,
        pl: 2,
        pr: 0.75,
        py: 0.5,
        backgroundColor: INK.bar,
        borderBottom: `1px solid ${INK.edge}`,
      }}>
        <Typography sx={{
          fontFamily: MONO_FONT,
          fontSize: '0.72rem',
          letterSpacing: '0.04em',
          color: INK.muted,
          flexGrow: 1,
        }}>
          {title || language}
        </Typography>
        <CopyButton text={code} label="Copy code" />
      </Box>
      <Box tabIndex={0} aria-label={`${title || language} code`} sx={{
        maxHeight,
        overflow: 'auto',
        '&:focus-visible': { outline: `2px solid ${INK.muted}`, outlineOffset: -2 },
      }}>
        <SyntaxHighlighter
          language={language}
          style={oneDark}
          customStyle={{
            margin: 0,
            padding: '16px 20px 18px',
            background: 'transparent',
            fontSize: '0.8rem',
            lineHeight: 1.65,
          }}
          codeTagProps={{ style: { fontFamily: MONO_FONT } }}
        >
          {code}
        </SyntaxHighlighter>
      </Box>
    </Box>
  );
}
