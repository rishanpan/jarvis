// V8.2 §greetings: what time of day it is where Rishan actually lives.
//
// The launch greeting used to be the literal string "Say good morning", so a 21:40
// launch still said good morning. This is the client half: the server can greet on
// its own, but the prompt the client sends must not contradict the clock.
//
// Europe/Berlin is the household timezone (CET/CEST). Intl does the DST work, so
// this is one function and one test, not a table of months.

const ZONE = 'Europe/Berlin';

/** The hour in Berlin at `date`, whatever the host clock's own zone is. */
export function berlinHour(date = new Date()) {
  const parts = new Intl.DateTimeFormat('en-GB', {
    timeZone: ZONE,
    hour: 'numeric',
    hour12: false,
  }).formatToParts(date);
  const hour = Number(parts.find((part) => part.type === 'hour')?.value);
  // en-GB with hour12:false can print "24" at midnight in some engines.
  return Number.isFinite(hour) ? hour % 24 : 12;
}

/**
 * Good morning until noon, afternoon until 18, evening until 22, late night after.
 * Boundaries are inclusive at the start: 12:00 is afternoon, 22:00 is late night.
 */
export function greetingFor(date = new Date()) {
  const hour = berlinHour(date);
  if (hour >= 5 && hour < 12) return 'Good morning';
  if (hour >= 12 && hour < 18) return 'Good afternoon';
  if (hour >= 18 && hour < 22) return 'Good evening';
  return 'Good late night';
}

/** The one instruction the client sends on boot, or an empty string to stay quiet. */
export function greetingPrompt(date = new Date()) {
  const greeting = greetingFor(date);
  const minutes = new Intl.DateTimeFormat('en-GB', {
    timeZone: ZONE, hour: '2-digit', minute: '2-digit', hour12: false,
  }).format(date);
  return `Say "${greeting}" to Rishan in one short sentence. It is ${minutes} in The Hague.`;
}
