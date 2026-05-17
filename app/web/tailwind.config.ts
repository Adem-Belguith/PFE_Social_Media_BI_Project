import type { Config } from "tailwindcss";

// Brand palette: signature yellow (#FFE600) accent on a black/grey
// neutral surface. Public-brand colours — derived from the brand's marketing
// site, not from any private brand assets. The yellow is reserved for
// primary CTAs + key emphasis; bulk UI uses the neutral scale so the
// yellow stays meaningful when it appears.
const brandYellow = "#FFE600";
const brandBlack = "#2E2E38";   // the preferred near-black (not pure #000)
const eyGrey900 = "#1A1A24";

const config: Config = {
  darkMode: ["class"],
  content: [
    "./app/**/*.{ts,tsx}",
    "./components/**/*.{ts,tsx}",
    "./lib/**/*.{ts,tsx}",
  ],
  theme: {
    container: { center: true, padding: "1rem", screens: { "2xl": "1280px" } },
    extend: {
      colors: {
        ey: {
          yellow: brandYellow,
          black: brandBlack,
          "grey-900": eyGrey900,
          "grey-700": "#4B4B5C",
          "grey-500": "#747487",
          "grey-300": "#C4C4CD",
          "grey-100": "#F0F0F4",
        },
        // shadcn/ui semantic tokens — mapped to brand palette.
        background: "hsl(var(--background))",
        foreground: "hsl(var(--foreground))",
        card: {
          DEFAULT: "hsl(var(--card))",
          foreground: "hsl(var(--card-foreground))",
        },
        primary: {
          DEFAULT: brandYellow,
          foreground: brandBlack,
        },
        secondary: {
          DEFAULT: "hsl(var(--secondary))",
          foreground: "hsl(var(--secondary-foreground))",
        },
        muted: {
          DEFAULT: "hsl(var(--muted))",
          foreground: "hsl(var(--muted-foreground))",
        },
        accent: {
          DEFAULT: "hsl(var(--accent))",
          foreground: "hsl(var(--accent-foreground))",
        },
        destructive: {
          DEFAULT: "hsl(var(--destructive))",
          foreground: "hsl(var(--destructive-foreground))",
        },
        border: "hsl(var(--border))",
        input: "hsl(var(--input))",
        ring: "hsl(var(--ring))",
      },
      fontFamily: {
        sans: ["Inter", "ui-sans-serif", "system-ui", "sans-serif"],
      },
      borderRadius: {
        lg: "var(--radius)",
        md: "calc(var(--radius) - 2px)",
        sm: "calc(var(--radius) - 4px)",
      },
    },
  },
  plugins: [require("tailwindcss-animate")],
};

export default config;
