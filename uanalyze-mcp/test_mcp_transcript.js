const assert = require('assert');
const { spawn } = require('child_process');
const path = require('path');

const TARGET_TOOL = 'uanalyze_transcript_credibility';
const serverPath = path.join(__dirname, 'server.js');
const server = spawn('node', [serverPath], {
  cwd: __dirname,
  env: process.env
});

let buffer = '';
let finished = false;

function done(code, err) {
  if (finished) return;
  finished = true;
  clearTimeout(timer);
  if (err) console.error('TEST FAILED:', err);
  server.kill();
  process.exit(code);
}

const timer = setTimeout(() => done(1, new Error('Timed out waiting for MCP server response')), 60000);

server.stdout.on('data', (data) => {
  buffer += data.toString();
  const lines = buffer.split('\n');
  buffer = lines.pop();

  for (const line of lines) {
    if (!line.trim()) continue;
    try {
      const msg = JSON.parse(line);
      handleMessage(msg);
    } catch (e) {
      console.log('Raw output:', line);
    }
  }
});

server.stderr.on('data', (data) => {
  console.error('Server STDERR:', data.toString());
});

server.on('error', (err) => done(1, err));

function handleMessage(msg) {
  try {
    if (msg.id === 1) {
      assert.ok(msg.result && msg.result.serverInfo, 'initialize response missing serverInfo');
      console.log('=== 1. Initialize Response ===');
      console.log('Server info:', msg.result.serverInfo);
      server.stdin.write(JSON.stringify({
        jsonrpc: '2.0',
        id: 2,
        method: 'tools/list',
        params: {}
      }) + '\n');
    } else if (msg.id === 2) {
      assert.ok(msg.result && Array.isArray(msg.result.tools), 'tools/list response invalid');
      const tools = msg.result.tools;
      console.log(`=== 2. Tools List Response (${tools.length} tools) ===`);
      const transcriptTool = tools.find((t) => t.name === TARGET_TOOL);
      assert.ok(transcriptTool, `Expected tool ${TARGET_TOOL} to be registered`);
      console.log(`${TARGET_TOOL} registered: true`);

      console.log(`\n=== 3. Calling ${TARGET_TOOL} for 2330 ===`);
      server.stdin.write(JSON.stringify({
        jsonrpc: '2.0',
        id: 3,
        method: 'tools/call',
        params: {
          name: TARGET_TOOL,
          arguments: {
            stock_code: '2330',
            text: '本季毛利率維持高檔，下季資本支出預計持續擴充先進製程產能，訂單能見度良好。'
          }
        }
      }) + '\n');
    } else if (msg.id === 3) {
      assert.ok(!msg.error, `RPC error: ${JSON.stringify(msg.error)}`);
      assert.ok(msg.result && !msg.result.isError, `Tool returned isError: ${JSON.stringify(msg.result)}`);
      const text = msg.result.content && msg.result.content[0] && msg.result.content[0].text;
      assert.ok(text && text.trim().length > 0, 'Tool returned empty text');
      assert.ok(!text.includes('無法產出報告'), `Tool failed to generate report: ${text.slice(0, 200)}`);
      console.log(`\n=== 4. ${TARGET_TOOL} Execution Result ===`);
      console.log(text.slice(0, 1200));
      console.log('\nPASS: test_mcp_transcript.js');
      done(0);
    }
  } catch (err) {
    done(1, err);
  }
}

server.stdin.write(JSON.stringify({
  jsonrpc: '2.0',
  id: 1,
  method: 'initialize',
  params: {
    protocolVersion: '2024-11-05',
    capabilities: {},
    clientInfo: { name: 'test-client', version: '1.0.0' }
  }
}) + '\n');
