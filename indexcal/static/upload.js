const input = document.querySelector('#log-files');
const container = document.querySelector('#file-options');
const template = document.querySelector('#file-option-template');
input.addEventListener('change', () => {
  container.replaceChildren();
  [...input.files].forEach((file, i) => {
    const node = template.content.cloneNode(true);
    node.querySelector('[data-filename]').textContent = file.name;
    for (const field of node.querySelectorAll('[data-option]')) field.name = `${field.dataset.option}_${i}`;
    const mode = node.querySelector('[data-option="alpha_mode"]');
    const history = node.querySelector('[data-history]');
    const manual = node.querySelector('[data-manual]');
    const match = /^LOG_(\d+_CH\d+)_/.exec(file.name);
    for (const option of history.querySelectorAll('[data-channel]')) {
      if (!match || option.dataset.channel !== match[1]) option.remove();
    }
    function update() {
      history.hidden = mode.value !== 'history';
      manual.hidden = mode.value !== 'manual';
      history.querySelector('select').disabled = history.hidden;
      history.querySelector('select').required = !history.hidden;
      manual.querySelector('input').disabled = manual.hidden;
      manual.querySelector('input').required = !manual.hidden;
    }
    mode.addEventListener('change', update);
    update();
    container.append(node);
  });
});
