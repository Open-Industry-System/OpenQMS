import type { InstallationChoice, ModelChoice } from '../../types/agentTask';

export function isControlledInstallation(installation: InstallationChoice) {
  return installation.plugin_key === 'openqms.controlled-d5-model';
}

export function modelInstallation(model: ModelChoice, installations: InstallationChoice[]) {
  const controlled = installations.filter(isControlledInstallation);
  if (model.installation_id) {
    return controlled.find(item => item.installation_id === model.installation_id);
  }
  // Older API responses can identify a model unambiguously when only one
  // controlled installation is available.
  return controlled.length === 1 ? controlled[0] : undefined;
}
