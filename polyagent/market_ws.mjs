// Public market-data bridge. stdout contains only inbound frames and lifecycle events.
const assets = process.argv.slice(2);
if (!assets.length || assets.some(asset => !/^\d+$/.test(asset))) process.exit(2);
if (typeof WebSocket !== 'function') {
  console.error('The market feed requires Node.js 22 or newer.');
  process.exit(2);
}
const emit = (kind, fields = {}) => {
  process.stdout.write(JSON.stringify({kind, received_at: Date.now() / 1000, ...fields}) + '\n');
};
let socket;
let stopping = false;
let attempts = 0;
let retryTimer;
let heartbeat;
let generation = 0;

function connect() {
  if (stopping) return;
  const connection = ++generation;
  emit('feed_reset', {reason: 'market_ws_connecting', connection});
  let lastMessage = Date.now();
  socket = new WebSocket('wss://ws-subscriptions-clob.polymarket.com/ws/market');
  heartbeat = setInterval(() => {
    if (Date.now() - lastMessage > 25000) {
      socket.close();
    } else if (socket.readyState === WebSocket.OPEN) {
      socket.send('PING');
    }
  }, 10000);
  socket.addEventListener('open', () => {
    socket.send(JSON.stringify({assets_ids: assets, type: 'market', custom_feature_enabled: true}));
  });
  socket.addEventListener('message', ({data}) => {
    lastMessage = Date.now();
    attempts = 0;
    if (typeof data === 'string') emit('market_ws_raw', {raw: data, connection});
    else socket.close();
  });
  socket.addEventListener('error', () => {
    emit('feed_reset', {reason: 'market_ws_connection_error', connection});
    socket.close();
  });
  socket.addEventListener('close', ({code}) => {
    clearInterval(heartbeat);
    if (stopping) return;
    emit('feed_reset', {reason: 'market_ws_disconnected', code, connection});
    const delay = Math.min(30000, 500 * 2 ** Math.min(attempts++, 6)) + Math.random() * 250;
    retryTimer = setTimeout(connect, delay);
  });
}

function stop() {
  stopping = true;
  clearTimeout(retryTimer);
  clearInterval(heartbeat);
  socket?.close();
  setTimeout(() => process.exit(0), 250).unref();
}
process.on('SIGINT', stop);
process.on('SIGTERM', stop);
process.stdin.on('data', () => socket?.close());
process.stdin.on('end', stop);
process.stdin.resume();
connect();
