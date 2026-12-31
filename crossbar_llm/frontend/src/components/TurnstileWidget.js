import { useEffect, useRef } from 'react';

const SCRIPT_URL = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit';
let scriptPromise;

function loadTurnstile() {
  if (window.turnstile) return Promise.resolve(window.turnstile);

  if (!scriptPromise) {
    scriptPromise = new Promise((resolve, reject) => {
      const script = document.createElement('script');
      script.src = SCRIPT_URL;
      script.async = true;

      const fail = () => {
        window.clearTimeout(timeout);
        script.remove();
        reject(new Error('Could not load browser verification.'));
      };
      const timeout = window.setTimeout(fail, 15000);
      script.onerror = fail;
      script.onload = () => {
        if (!window.turnstile) {
          fail();
          return;
        }
        window.clearTimeout(timeout);
        resolve(window.turnstile);
      };
      document.head.appendChild(script);
    }).catch((error) => {
      scriptPromise = undefined;
      throw error;
    });
  }

  return scriptPromise;
}

export default function TurnstileWidget({ siteKey, action, onVerify, onError }) {
  const container = useRef(null);

  useEffect(() => {
    let active = true;
    let turnstile;
    let widgetId;

    loadTurnstile().then((api) => {
      if (!active) return;
      turnstile = api;
      widgetId = api.render(container.current, {
        sitekey: siteKey,
        action,
        callback: (token) => { if (active) onVerify(token); },
        'error-callback': () => { if (active) onError(); },
        'expired-callback': () => { if (active) onError(); },
        'timeout-callback': () => { if (active) onError(); },
      });
    }).catch(() => {
      if (active) onError();
    });

    return () => {
      active = false;
      if (widgetId != null) turnstile.remove(widgetId);
    };
  }, [siteKey, action, onVerify, onError]);

  return <div ref={container} />;
}
