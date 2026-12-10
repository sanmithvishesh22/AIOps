import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { useResource } from '../src/api/useResource.js';

function Probe({ read }) {
  const state = useResource(read, 'anomalies');
  return <output>{state.rows?.[0]?.value ?? state.status}</output>;
}

describe('useResource refresh', () => {
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it('refreshes after the 15-second ingestion cadence without overlapping reads', async () => {
    vi.useFakeTimers();
    const read = vi.fn()
      .mockResolvedValueOnce([{ value: 1 }])
      .mockResolvedValueOnce([{ value: 2 }]);
    render(<Probe read={read} />);

    await act(async () => { await Promise.resolve(); });
    expect(read).toHaveBeenCalledTimes(1);
    expect(screen.getByText('1')).toBeInTheDocument();

    await act(async () => { await vi.advanceTimersByTimeAsync(15_000); });
    expect(read).toHaveBeenCalledTimes(2);
    expect(screen.getByText('2')).toBeInTheDocument();
  });
});
