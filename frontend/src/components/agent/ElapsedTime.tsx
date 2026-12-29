import { useEffect, useState } from 'react';

// Measure the current wait independently of polling and background tab throttling.
export default function ElapsedTime() {
  const [seconds, setSeconds] = useState(0);
  useEffect(() => {
    const start = performance.now();
    const timer = setInterval(() => setSeconds(Math.floor((performance.now() - start) / 1000)), 1000);
    return () => clearInterval(timer);
  }, []);
  return <span role="timer" aria-live="off" style={{ whiteSpace: 'nowrap', fontVariantNumeric: 'tabular-nums' }}>
    已用 {seconds} 秒
  </span>;
}
