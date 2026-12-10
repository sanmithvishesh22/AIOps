import { useEffect, useState } from 'react';

import { normalizeReadError } from './errors.js';

const LOADING = Object.freeze({ status: 'loading', rows: null, error: null });
const REFRESH_INTERVAL_MS = 15_000;

// Loads one read-API resource and reports a four-state result:
//
//   loading  — request in flight
//   empty    — a 200 with [] (a valid, successful answer, never an error)
//   ready    — a non-empty array of records
//   error    — a sanitized failure (see api/errors.js)
//
// A state change (mode switch, retry) re-runs the read; a result that arrives
// after unmount or after a newer request is discarded.
export function useResource(read, resource) {
  const [state, setState] = useState(LOADING);

  useEffect(() => {
    let cancelled = false;
    let timer;
    const load = async () => {
      try {
        const rows = await read(resource);
        if (cancelled) return;
        if (!Array.isArray(rows)) {
          setState({ status: 'error', rows: null, error: normalizeReadError({ code: 'malformed' }) });
        } else {
          setState({ status: rows.length === 0 ? 'empty' : 'ready', rows, error: null });
        }
      } catch (error) {
        if (cancelled) return;
        setState({ status: 'error', rows: null, error: normalizeReadError(error) });
      }
      if (!cancelled) timer = setTimeout(load, REFRESH_INTERVAL_MS);
    };
    setState(LOADING);
    void load();
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [read, resource]);

  return state;
}
