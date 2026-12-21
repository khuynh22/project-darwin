import { expect, test, type WebSocketRoute } from '@playwright/test';
import type { WorldSnapshot } from '../lib/ws';

const SESSION = 'retryfixture';

function snapshot(turn: number): WorldSnapshot {
  return {
    session_id: SESSION,
    turn,
    agents: [{
      agent_id: 'red', display_name: 'Red', provider: 'stub', model: 'stub',
      balance: 10, alive: true, spouse: null, allies: [], enemies: [], sprite: 'red',
      consecutive_errors: 0, last_error: null, trust_score: 50, steal_count: 0,
      inventory: {}, specialty: 'ore', invested: 0, rest_bonus: false, will_target: null,
    }],
    recent_thoughts: [],
  };
}

test('Retry submits only the unfinished turns after the pause clears', async ({ page }) => {
  let socket: WebSocketRoute | undefined;
  let resumeCount = 0;
  const operations: string[] = [];

  await page.routeWebSocket(`**/ws/${SESSION}`, (connection) => {
    socket = connection;
    socket.send(JSON.stringify({ event: 'snapshot', snapshot: snapshot(0) }));
  });
  await page.route(`**/sessions/${SESSION}/**`, async (route) => {
    const url = new URL(route.request().url());
    const operation = url.pathname.replace(`/sessions/${SESSION}/`, '');
    const reply = (json: object, status = 200) => route.fulfill({ json, status });

    if (operation === 'state') return reply(snapshot(0));
    expect(route.request().method()).toBe('POST');
    operations.push(operation + url.search);
    if (operation === 'simulation/resume') {
      resumeCount++;
      if (resumeCount === 1) return reply({ error: 'temporary failure' }, 503);
      return reply({ resumed: true, turn: 5 });
    }
    if (operation === 'run' && url.searchParams.get('turns') === '10') {
      const pause = { agent_id: 'red', remaining_turns: 5, reason: 'InvalidToolCalls' };
      socket?.send(JSON.stringify({ event: 'simulation_paused', snapshot: snapshot(5), turn: 5, ...pause }));
      return reply({ paused: true, final_turn: 5, ...pause });
    }
    if (operation === 'run' && url.searchParams.get('turns') === '5') {
      socket?.send(JSON.stringify({ event: 'turn', snapshot: snapshot(10) }));
      return reply({ final_turn: 10 });
    }
    return reply({ error: 'unexpected operation' }, 400);
  });

  await page.goto(`/session/${SESSION}`);
  await expect.poll(() => Boolean(socket)).toBe(true);
  await page.getByRole('button', { name: '+10', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: 'A critter got stuck' })
    .and(page.locator('[data-state="open"]'));
  await expect(dialog.getByText('InvalidToolCalls')).toBeVisible();
  await expect(page.getByText('05', { exact: true })).toBeVisible();
  await dialog.getByRole('button', { name: 'Retry' }).click();
  await expect(dialog.getByText('Could not clear the pause.')).toBeVisible();
  expect(operations).toEqual(['run?turns=10', 'simulation/resume']);

  await dialog.getByRole('button', { name: 'Retry' }).click();
  await expect.poll(() => operations).toEqual([
    'run?turns=10', 'simulation/resume', 'simulation/resume', 'run?turns=5',
  ]);
  await expect(dialog).toHaveCount(0);
  await expect(page.getByText('10', { exact: true })).toBeVisible();
});

test('a self-paced session can recover one paused critter at a time', async ({ page }) => {
  let current: WorldSnapshot = {
    ...snapshot(3),
    clock_mode: 'self_paced',
    tick: 1000,
    agents: [
      { ...snapshot(3).agents[0], decision_paused: true, last_error: 'InvalidToolCalls' },
      { ...snapshot(3).agents[0], agent_id: 'blue', sprite: 'blue', display_name: 'Blue',
        decision_paused: true, last_error: 'TimeoutError' },
      { ...snapshot(3).agents[0], agent_id: 'green', sprite: 'green', display_name: 'Green' },
    ],
  };
  let socket: WebSocketRoute | undefined;
  const operations: string[] = [];
  await page.routeWebSocket(`**/ws/${SESSION}`, (connection) => {
    socket = connection;
    socket.send(JSON.stringify({ event: 'snapshot', snapshot: current }));
  });
  await page.route(`**/sessions/${SESSION}/**`, async (route) => {
    const url = new URL(route.request().url());
    const operation = url.pathname.replace(`/sessions/${SESSION}/`, '') + url.search;
    if (operation === 'state') return route.fulfill({ json: current });
    expect(route.request().method()).toBe('POST');
    operations.push(operation);
    if (operation === 'simulation/resume?agent_id=red') {
      current = { ...current, agents: current.agents.map((a) =>
        a.agent_id === 'red' ? { ...a, decision_paused: false, last_error: null } : a,
      ) };
    } else if (operation === 'agents/blue/remove') {
      current = { ...current, agents: current.agents.map((a) =>
        a.agent_id === 'blue' ? { ...a, decision_paused: false, last_error: null, alive: false } : a,
      ) };
    } else {
      return route.fulfill({ status: 400, json: { error: 'Unexpected operation' } });
    }
    socket?.send(JSON.stringify({ event: 'snapshot', snapshot: current }));
    return route.fulfill({ json: { ok: true } });
  });

  await page.goto(`/session/${SESSION}`);
  await expect.poll(() => Boolean(socket)).toBe(true);
  const red = page.getByRole('group', { name: 'Red recovery' });
  const blue = page.getByRole('group', { name: 'Blue recovery' });
  await expect(red.getByText('Decision paused · InvalidToolCalls')).toBeVisible();
  await expect(blue.getByText('Decision paused · TimeoutError')).toBeVisible();
  await expect(page.getByRole('group', { name: 'Green recovery' })).toHaveCount(0);
  await expect(page.getByRole('dialog', { name: 'A critter got stuck' })).toHaveCount(0);
  await red.getByRole('button', { name: 'Retry' }).click();
  await expect(red).toHaveCount(0);
  await expect(blue).toBeVisible();
  await blue.getByRole('button', { name: 'Remove agent' }).click();
  await expect(blue).toHaveCount(0);
  await expect(page.getByText('2/3 alive', { exact: true })).toBeVisible();
  expect(operations).toEqual(['simulation/resume?agent_id=red', 'agents/blue/remove']);
});
