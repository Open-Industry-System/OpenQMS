import React from "react";
import { Grid, Slider } from "antd";

interface TimelineSliderProps {
  periods: string[];
  currentPeriod: string;
  onChange: (period: string) => void;
}

const TimelineSlider: React.FC<TimelineSliderProps> = ({
  periods,
  currentPeriod,
  onChange,
}) => {
  const { md } = Grid.useBreakpoint();
  if (periods.length === 0) return null;

  const currentIndex = periods.indexOf(currentPeriod);
  const marks: Record<number, string> = {};
  periods.forEach((p, i) => {
    if (md || i === 0 || i === periods.length - 1) marks[i] = p;
  });

  return (
    <div style={{ margin: md ? "16px 0" : "16px 24px" }}>
      <Slider
        min={0}
        max={periods.length - 1}
        value={currentIndex >= 0 ? currentIndex : periods.length - 1}
        marks={marks}
        onChange={(val) => onChange(periods[val])}
        tooltip={{ formatter: (val) => periods[val ?? 0] }}
      />
    </div>
  );
};

export default TimelineSlider;
