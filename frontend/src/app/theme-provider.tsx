import {
  createContext,
  type PropsWithChildren,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";

export type Theme = "light" | "dark" | "system";
type ResolvedTheme = Exclude<Theme, "system">;

export type AccentPreset = "cobalt" | "indigo" | "emerald" | "amber" | "rose" | "mono";
export type ThinkingVariant = "wave" | "spin" | "stars" | "infinity";

export const ACCENT_PRESETS: readonly {
  id: AccentPreset;
  label: string;
  swatch: string;
}[] = [
  { id: "cobalt", label: "钴蓝", swatch: "#3080ff" },
  { id: "indigo", label: "靛蓝", swatch: "#6366f1" },
  { id: "emerald", label: "翡翠", swatch: "#10b981" },
  { id: "amber", label: "琥珀", swatch: "#f59e0b" },
  { id: "rose", label: "玫瑰", swatch: "#f43f5e" },
  { id: "mono", label: "极简", swatch: "#171717" },
] as const;

export const THINKING_VARIANTS: readonly {
  id: ThinkingVariant;
  label: string;
  description: string;
}[] = [
  { id: "wave", label: "点波", description: "对角波纹点阵" },
  { id: "spin", label: "点旋转", description: "轨道彗星点阵" },
  { id: "stars", label: "星星", description: "交错微光星群" },
  { id: "infinity", label: "无限", description: "无限轨道流光" },
] as const;

interface ThemeContextValue {
  theme: Theme;
  resolvedTheme: ResolvedTheme;
  setTheme: (theme: Theme) => void;
  accent: AccentPreset;
  setAccent: (accent: AccentPreset) => void;
  thinkingVariant: ThinkingVariant;
  setThinkingVariant: (variant: ThinkingVariant) => void;
}

const THEME_STORAGE_KEY = "harness-agent-theme";
const ACCENT_STORAGE_KEY = "harness-agent-accent";
const THINKING_VARIANT_STORAGE_KEY = "harness-agent-thinking-variant";
const ThemeContext = createContext<ThemeContextValue | null>(null);

export function ThemeProvider({ children }: PropsWithChildren) {
  const [theme, setTheme] = useState<Theme>(readStoredTheme);
  const [accent, setAccent] = useState<AccentPreset>(readStoredAccent);
  const [thinkingVariant, setThinkingVariant] = useState<ThinkingVariant>(readStoredThinkingVariant);
  const [systemTheme, setSystemTheme] = useState<ResolvedTheme>(readSystemTheme);
  const resolvedTheme = theme === "system" ? systemTheme : theme;

  useEffect(() => {
    const media = window.matchMedia("(prefers-color-scheme: dark)");
    const handleChange = () => setSystemTheme(media.matches ? "dark" : "light");
    handleChange();
    media.addEventListener("change", handleChange);
    return () => media.removeEventListener("change", handleChange);
  }, []);

  useEffect(() => {
    const root = document.documentElement;
    root.classList.toggle("dark", resolvedTheme === "dark");
    root.dataset.theme = resolvedTheme;
    root.dataset.accent = accent;
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, theme);
      window.localStorage.setItem("sb-agent-theme", theme);
      window.localStorage.setItem(ACCENT_STORAGE_KEY, accent);
      window.localStorage.setItem(THINKING_VARIANT_STORAGE_KEY, thinkingVariant);
    } catch {
      // 忽略无痕模式或受限存储异常
    }
  }, [accent, resolvedTheme, theme, thinkingVariant]);

  const value = useMemo(
    () => ({
      theme,
      resolvedTheme,
      setTheme,
      accent,
      setAccent,
      thinkingVariant,
      setThinkingVariant,
    }),
    [accent, resolvedTheme, theme, thinkingVariant],
  );

  return <ThemeContext.Provider value={value}>{children}</ThemeContext.Provider>;
}

export function useTheme(): ThemeContextValue {
  const value = useContext(ThemeContext);
  if (!value) {
    throw new Error("useTheme 必须在 ThemeProvider 内使用。");
  }
  return value;
}

export function useOptionalTheme(): ThemeContextValue | null {
  return useContext(ThemeContext);
}

function readStoredTheme(): Theme {
  try {
    const value = window.localStorage.getItem(THEME_STORAGE_KEY);
    return value === "light" || value === "dark" || value === "system"
      ? value
      : "light";
  } catch {
    return "light";
  }
}

function readStoredAccent(): AccentPreset {
  try {
    const value = window.localStorage.getItem(ACCENT_STORAGE_KEY);
    return ACCENT_PRESETS.some((item) => item.id === value)
      ? (value as AccentPreset)
      : "cobalt";
  } catch {
    return "cobalt";
  }
}

function readStoredThinkingVariant(): ThinkingVariant {
  try {
    const value = window.localStorage.getItem(THINKING_VARIANT_STORAGE_KEY);
    return THINKING_VARIANTS.some((item) => item.id === value)
      ? (value as ThinkingVariant)
      : "wave";
  } catch {
    return "wave";
  }
}

function readSystemTheme(): ResolvedTheme {
  return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}
