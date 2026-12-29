import { Steps } from "antd";
import { WarningOutlined } from "@ant-design/icons";

interface WizardStepNavigationProps {
  label: string;
  titles: string[];
  currentStep: number;
  completedSteps: Set<number>;
  maxReachableStep: number;
  warnings: number[];
  onStepClick: (step: number) => void;
}

export default function WizardStepNavigation({
  label,
  titles,
  currentStep,
  completedSteps,
  maxReachableStep,
  warnings,
  onStepClick,
}: WizardStepNavigationProps) {
  const canVisit = (step: number) => step < currentStep || step <= maxReachableStep;
  const selectStep = (step: number) => {
    if (canVisit(step)) onStepClick(step);
  };

  return (
    <>
      <Steps
        className="qf-fmea-wizard__desktop-steps"
        direction="vertical"
        size="small"
        current={currentStep}
        items={titles.map((title, step) => ({
          title,
          status: warnings.includes(step)
            ? "error"
            : completedSteps.has(step)
              ? "finish"
              : step === currentStep
                ? "process"
                : "wait",
          icon: warnings.includes(step)
            ? <WarningOutlined style={{ color: "var(--qf-amber)" }} />
            : undefined,
        }))}
        onChange={selectStep}
      />
      <select
        className="qf-fmea-wizard__mobile-steps"
        aria-label={label}
        value={currentStep}
        onChange={event => selectStep(Number(event.target.value))}
      >
        {titles.map((title, step) => (
          <option key={step} value={step} disabled={step !== currentStep && !canVisit(step)}>
            {step + 1}. {title}{warnings.includes(step) ? " ⚠" : completedSteps.has(step) ? " ✓" : ""}
          </option>
        ))}
      </select>
    </>
  );
}
