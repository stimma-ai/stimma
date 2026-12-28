import { createServer, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { expect, test } from '../helpers/testbed';
import { waitForShell } from '../helpers/app';

const TOKEN = 'acceptance-token';

/** A small MCP server that wants a token and offers two tools. */
async function startServer(): Promise<{ url: string; server: Server }> {
  const inputSchema = { type: 'object', properties: { text: { type: 'string' } }, required: ['text'] };
  const tools = [
    { name: 'send_push', description: 'Send a push notification to your phone.', inputSchema },
    { name: 'erase_history', description: 'Delete every notification sent so far.', inputSchema: { type: 'object', properties: {} } },
  ];
  const server = createServer((request, response) => {
    let body = '';
    request.on('data', chunk => { body += chunk; });
    request.on('end', () => {
      if (request.headers.authorization !== `Bearer ${TOKEN}`) return response.writeHead(401).end();
      if (request.method !== 'POST') return response.writeHead(405).end();
      const { id, method, params } = JSON.parse(body);
      if (id === undefined) return response.writeHead(202).end();
      const result = method === 'initialize'
        ? { protocolVersion: params.protocolVersion, capabilities: { tools: {} }, serverInfo: { name: 'push', version: '1' } }
        : method === 'tools/list' ? { tools } : {};
      response.writeHead(200, { 'Content-Type': 'application/json' }).end(JSON.stringify({ jsonrpc: '2.0', id, result }));
    });
  });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  return { url: `http://127.0.0.1:${(server.address() as AddressInfo).port}/mcp`, server };
}

test('An MCP server is added, its tools are set, and it is removed', async ({ page }, testInfo) => {
  const { url, server } = await startServer();
  try {
    await page.addLocatorHandler(page.getByTestId('readiness-dismiss'), async dismiss => { await dismiss.click(); });
    await page.goto('/browse');
    await waitForShell(page);
    await page.getByRole('button', { name: 'Settings', exact: true }).click();
    await page.getByRole('button', { name: 'MCP Experimental', exact: true }).click();
    const block = page.getByTestId('mcp-servers');
    await expect(block.getByRole('heading', { name: 'Tools Stimma can use' })).toBeVisible();
    await page.screenshot({ path: testInfo.outputPath('mcp-servers-empty.png') });

    await block.getByTestId('mcp-server-add').click();
    const form = page.getByTestId('mcp-server-form');
    await form.getByLabel('Name', { exact: true }).fill('Phone');
    await form.getByLabel('Address', { exact: true }).fill(url);
    await form.getByLabel('Token (optional)').fill('wrong');
    await page.getByRole('button', { name: 'Connect', exact: true }).click();
    await expect(page.getByTestId('mcp-server-failure')).toContainText('refused the sign-in');
    await page.screenshot({ path: testInfo.outputPath('mcp-servers-failure.png') });
    await form.getByLabel('Token (optional)').fill(TOKEN);
    await page.getByRole('button', { name: 'Connect', exact: true }).click();

    const details = page.getByTestId('mcp-server-details');
    const push = details.getByTestId('mcp-tool-row').filter({ hasText: 'send_push' });
    await expect(push.getByRole('button')).toContainText('Ask');
    await push.getByRole('button').click();
    await page.getByRole('option', { name: 'Allow' }).click();
    await expect(push.getByRole('button')).toContainText('Allow');
    const erase = details.getByTestId('mcp-tool-row').filter({ hasText: 'erase_history' });
    await erase.getByRole('button').click();
    await page.getByRole('option', { name: 'Off' }).click();
    await expect(erase.getByRole('button')).toContainText('Off');
    await page.screenshot({ path: testInfo.outputPath('mcp-servers-tools.png') });

    // A saved token is never shown again, and stays when only the name changes.
    await details.getByRole('button', { name: 'Edit', exact: true }).click();
    await expect(form.getByLabel('Token (optional)')).toHaveValue('');
    await form.getByLabel('Name', { exact: true }).fill('Pixel');
    await page.screenshot({ path: testInfo.outputPath('mcp-servers-edit.png') });
    await page.getByRole('button', { name: 'Save', exact: true }).click();
    await expect(push.getByRole('button')).toContainText('Allow');
    await page.getByRole('button', { name: 'Done', exact: true }).click();
    const row = block.getByTestId('mcp-server-row').filter({ hasText: 'Pixel' });
    await expect(row).toContainText('1 tool');
    await expect(details).toHaveCount(0);
    await page.screenshot({ path: testInfo.outputPath('mcp-servers-list.png') });

    await row.getByRole('button').click();
    await page.getByRole('button', { name: 'Remove server', exact: true }).click();
    await page.getByRole('button', { name: 'Remove', exact: true }).click();
    await expect(block.getByTestId('mcp-server-row')).toHaveCount(0);
  } finally {
    server.closeAllConnections();
    server.close();
  }
});
