/**
 * Zaya 24/7 Production Server CommonJS Entry Point (cPanel Passenger)
 */
(async () => {
  try {
    await import('./server/zaya-node-backend/server.js');
  } catch (err) {
    console.error('Fatal error starting Zaya production backend:', err);
    process.exit(1);
  }
})();
