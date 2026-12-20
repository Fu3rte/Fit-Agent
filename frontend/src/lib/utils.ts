import { clsx, type ClassValue } from "clsx";
import { twMerge } from "tailwind-merge";

export const cn = (...inputs: ClassValue[]) => twMerge(clsx(inputs));
export const dateFromIso = (iso: string): Date => new Date(`${iso}T00:00:00`);
export const isoFromDate = (date: Date): string => date.toLocaleDateString("en-CA");

const TIMESTAMP_FORMAT = new Intl.DateTimeFormat("sv-SE", {
  year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false,
});

export const formatTimestamp = (millis: number): string => TIMESTAMP_FORMAT.format(new Date(millis));
