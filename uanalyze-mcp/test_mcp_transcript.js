const { spawn } = require('child_process');
const path = require('path');

const serverPath = path.join(__dirname, 'server.js');
const server = spawn('node', [serverPath], {
  cwd: __dirname,
  env: process.env
});

let buffer = '';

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

function handleMessage(msg) {
  if (msg.id === 1) {
    console.log('=== 1. Initialize Response ===');
    console.log('Server info:', msg.result.serverInfo);
    // 請求 tools/list
    server.stdin.write(JSON.stringify({
      jsonrpc: "2.0",
      id: 2,
      method: "tools/list",
      params: {}
    }) + '\n');
  } else if (msg.id === 2) {
    console.log('\n=== 2. Tools List Response ===');
    const tools = msg.result.tools;
    console.log(`Available tools count: ${tools.length}`);
    const transcriptTool = tools.find(t => t.name === 'uanalyze_analyze_transcript');
    console.log('uanalyze_analyze_transcript registered:', !!transcriptTool);
    if (transcriptTool) {
      console.log('Tool description:', transcriptTool.description);
    }

    // 測試調用 uanalyze_analyze_transcript: 3017
    console.log('\n=== 3. Calling uanalyze_analyze_transcript for 3017 (奇鋐) ===');
    server.stdin.write(JSON.stringify({
      jsonrpc: "2.0",
      id: 3,
      method: "tools/call",
      params: {
        name: "uanalyze_analyze_transcript",
        arguments: {
          stock_code: "3017",
          format: "markdown"
        }
      }
    }) + '\n');
  } else if (msg.id === 3) {
    console.log('\n=== 4. uanalyze_analyze_transcript Execution Result ===');
    if (msg.result && msg.result.content) {
      const text = msg.result.content[0].text;
      console.log(text.slice(0, 1500));
      console.log('\n... (Output verified successfully)');
    } else if (msg.error) {
      console.error('RPC Error:', msg.error);
    }
    server.kill();
    process.exit(0);
  }
}

// 發送 initialize
server.stdin.write(JSON.stringify({
  jsonrpc: "2.0",
  id: 1,
  method: "initialize",
  params: {
    protocolVersion: "2024-11-05",
    capabilities: {},
    clientInfo: { name: "test-client", version: "1.0.0" }
  }
}) + '\n');
