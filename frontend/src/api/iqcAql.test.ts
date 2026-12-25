import { expect, it, vi } from 'vitest';
import client from './client';
import { listAqlConfigs, updateAqlConfig } from './iqcAql';

vi.mock('./client', () => ({ default: { get: vi.fn(), put: vi.fn() } }));

it('keeps the selected product line when saving an AQL override', async () => {
  vi.mocked(client.get).mockResolvedValue({ data: [] });
  vi.mocked(client.put).mockResolvedValue({ data: {} });
  const value = { config_value: '6500' };
  await listAqlConfigs('LINE-A');
  await updateAqlConfig('ppm_threshold_high', value, 'LINE-A');
  const options = { params: { product_line_code: 'LINE-A' } };
  expect(client.get).toHaveBeenCalledWith('/iqc/aql-config', options);
  expect(client.put).toHaveBeenCalledWith('/iqc/aql-config/ppm_threshold_high', value, options);
});
