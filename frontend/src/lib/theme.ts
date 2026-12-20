export type Theme = "light" | "dark";
const STORAGE_KEY = "fitagent-theme";

export const getTheme = (): Theme => (localStorage.getItem(STORAGE_KEY) === "dark" ? "dark" : "light");
export const initTheme = (): void => { document.documentElement.classList.toggle("dark", getTheme() === "dark"); };
export const setTheme = (theme: Theme): void => {
  localStorage.setItem(STORAGE_KEY, theme);
  document.documentElement.classList.toggle("dark", theme === "dark");
};

initTheme();
