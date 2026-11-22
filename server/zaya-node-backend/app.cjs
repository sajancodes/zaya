/**
 * cPanel Phusion Passenger CommonJS Adapter
 * Ensures compatibility with Passenger's node-loader.js
 */
(async () => {
  try {
    await import('./server.js');
  } catch (err) {
    console.error('Fatal error starting Zaya backend:', err);
    process.exit(1);
  }
})();
