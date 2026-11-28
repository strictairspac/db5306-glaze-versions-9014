import {esc} from '../../utils/dom.js';
import {statusLabels} from '../../constants/workflow.js';
export function badge(status, label) {
  return `<span class="status" data-state="${esc(status)}">${esc(label || statusLabels[status] || status)}</span>`;
}
