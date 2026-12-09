FROM mcr.microsoft.com/playwright:v1.62.1-noble

WORKDIR /app

RUN apt-get update && apt-get install -y curl x11vnc websockify novnc x11-utils && rm -rf /var/lib/apt/lists/*

COPY package.json ./
RUN npm install --production --no-cache && npx patchright install chromium

COPY server.js session-recovery.js start.sh ./
RUN chmod +x start.sh

EXPOSE 9225 6080

# Headed Chromium under Xvfb — LinkedIn fingerprints headless hard.
# start.sh pins Xvfb to a fixed display and layers x11vnc+websockify/noVNC
# on top, so the human-relogin lane is always one click (noVNC on 6080)
# instead of injection surgery.
CMD ["./start.sh"]
