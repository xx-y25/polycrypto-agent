// Optional BTC reference recorder. Node 22+ and existing read-feed credentials.
import { appendFileSync, mkdirSync } from 'node:fs';
import { dirname, resolve } from 'node:path';

const output = resolve(process.argv[2] ?? 'data/btc5m/prices.jsonl');
const seconds = Number(process.argv[3] ?? 0);
if (!Number.isFinite(seconds) || seconds < 0) throw new Error('seconds must be >= 0');
const auth = {
  apiKey: process.env.POLY_API_KEY,
  secret: process.env.POLY_API_SECRET,
  passphrase: process.env.POLY_API_PASSPHRASE,
};
const chainlinkKey = process.env.CHAINLINK_API_KEY;
if (Object.values(auth).some(value => !value) || !chainlinkKey) {
  console.error('Set the existing CLOB API credentials and CHAINLINK_API_KEY locally.');
  process.exit(1);
}
if (typeof WebSocket !== 'function') throw new Error('Node.js 22 or newer is required');
const channels = new Map([
  ['price.crypto', 'spot'],
  ['price.crypto.twap', 'twap60'],
]);
const rawOutput = output + '.raw.jsonl';
mkdirSync(dirname(output), { recursive: true });
const write = (file, row) => appendFileSync(file, JSON.stringify(row) + '\n', { mode: 0o600 });
const gap = reason => write(output, {kind: 'gap', received_at: Date.now() / 1000, reason});
let socket, retryTimer, watchdog, durationTimer;
let stopping = false;
let retries = 0;

function stop(code = 0) {
  if (stopping) return;
  stopping = true;
  clearTimeout(retryTimer);
  clearTimeout(durationTimer);
  clearInterval(watchdog);
  gap('reference_recorder_stopped');
  socket?.close();
  setTimeout(() => process.exit(code), 250).unref();
}

function onData(message, received, sequences) {
  const feed = channels.get(message.channel);
  const previous = sequences.get(message.channel);
  if (!Number.isSafeInteger(message.seq) || Number(message.dropped ?? 0) > 0 ||
      (previous !== undefined && message.seq !== previous + 1)) {
    throw new Error('sequence_gap');
  }
  const payload = message.payload;
  if (payload.source !== 'chainlink' || payload.symbol !== 'btcusd') {
    throw new Error('unexpected_provider_or_symbol');
  }
  const data = message.snapshot ? payload.data : [payload];
  const observations = data.map(observation => {
    const value = Number(observation.full_accuracy_value ?? observation.value);
    const timestamp = Number(observation.timestamp) / 1000;
    if (!Number.isFinite(value) || value <= 0 || !Number.isFinite(timestamp) ||
        timestamp <= 0 || timestamp > received) throw new Error('invalid_observation');
    return {kind: 'price', symbol: 'BTC', source: 'chainlink', feed, value,
      timestamp, received_at: received, sequence: message.seq};
  });
  for (const row of observations) write(output, row);
  sequences.set(message.channel, message.seq);
}

function connect() {
  if (stopping) return;
  const sequences = new Map();
  let lastData = Date.now();
  gap('reference_connecting');
  socket = new WebSocket('wss://ws-live-v2.polymarket.com/ws');
  socket.addEventListener('open', () => {
    socket.send(JSON.stringify({op: 'auth', rid: 'auth', auth, chainlink_api_key: chainlinkKey}));
  });
  watchdog = setInterval(() => {
    if (Date.now() - lastData > 25000) socket.close();
  }, 5000);
  socket.addEventListener('message', ({data}) => {
    const received = Date.now() / 1000;
    try {
      const raw = String(data);
      const message = JSON.parse(raw);
      if (message.op === 'authed') {
        socket.send(JSON.stringify({op: 'subscribe', rid: 'btc-prices',
          subscriptions: [...channels].map(([channel, feed]) => ({
            channel, filter: {symbol: 'btcusd', provider: 'chainlink',
              ...(feed === 'twap60' ? {window_seconds: 60} : {})},
          })),
        }));
      } else if (message.op === 'subscribed' && message.provider !== 'chainlink') {
        throw new Error('unexpected_provider');
      } else if (message.op === 'error') {
        if (message.code === 'auth_unavailable') {
          gap('reference_auth_unavailable');
          socket.close();
          return;
        }
        // Authentication messages and outbound frames are excluded from the raw journal.
        console.error('Reference feed rejected authentication or subscription.');
        stop(1);
      } else if (channels.has(message.channel) && message.payload) {
        write(rawOutput, {kind: 'reference_ws_raw', received_at: received, raw});
        onData(message, received, sequences);
        lastData = Date.now();
        retries = 0;
      }
    } catch {
      gap('invalid_reference_frame');
      console.error('Invalid reference data; resetting the subscription.');
      socket.close();
    }
  });
  socket.addEventListener('error', () => {
    gap('reference_connection_error');
    console.error('Reference WebSocket connection error.');
    socket.close();
  });
  socket.addEventListener('close', ({code}) => {
    clearInterval(watchdog);
    if (stopping) return;
    gap('reference_disconnected');
    if ([4001, 4008].includes(code)) {
      console.error(`Reference feed closed with code ${code}.`);
      stop(1);
      return;
    }
    const delay = Math.min(30000, 500 * 2 ** Math.min(retries++, 6)) + Math.random() * 250;
    retryTimer = setTimeout(connect, delay);
  });
}

process.on('SIGINT', () => stop());
process.on('SIGTERM', () => stop());
if (seconds) durationTimer = setTimeout(() => stop(), seconds * 1000);
connect();
