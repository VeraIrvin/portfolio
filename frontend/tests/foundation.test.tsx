import { render, screen } from '@testing-library/react';
import { expect, test } from 'vitest';
import { App } from '../src/App';

test('signals unavailable data without presenting the time as free', () => {
  render(<App />);
  expect(screen.getByRole('heading', { name: 'Schedule', level: 1 })).not.toBeNull();
  expect(screen.getByRole('status').textContent).toBe('Schedule unavailable');
  expect(screen.queryByRole('button', { name: 'Propose a meeting' })).toBeNull();
});
