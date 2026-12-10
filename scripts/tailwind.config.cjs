module.exports = {
  content: ["./src/kobra_queue/static/index.html", "./src/kobra_queue/static/studio.js"],
  darkMode: ['selector', '[data-theme="dark"]'],
  theme: {
    extend: {
      fontFamily: {
        sans: ['Inter', 'system-ui', '-apple-system', 'sans-serif'],
        mono: ['JetBrains Mono', 'ui-monospace', 'SFMono-Regular', 'monospace'],
      },
      colors: {
        obsidian: '#090B10',
        surface: '#11151D',
        surface2: '#171C26',
        emerald: { 500: '#10B981' },
        cyan: { 500: '#06B6D4' },
        amber: { 500: '#F59E0B' },
        rose: { 400: '#FB7185' },
        red: { 500: '#EF4444' },
      }
    }
  }
};
