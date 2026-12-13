// Erros de carregamento não equivalem a uma consulta vazia.
window.dfAviso = function (text) {
  let box = document.getElementById('df-aviso');
  if (box) return;
  box = document.createElement('div');
  box.id = 'df-aviso';
  box.setAttribute('role','alert');
  for (const id of ['updated-at','snapshot-date','updated-badge','generated-badge',
    'party-context-note','deputy-note','update-schedule-note']) {
    const field = document.getElementById(id);
    if (field && /carregando|em preparo/i.test(field.textContent)) field.textContent = 'Indisponível';
  }
  const retry = document.createElement('button');
  retry.type = 'button';
  retry.textContent = 'Tentar de novo';
  retry.addEventListener('click', () => location.reload());
  box.append(text || 'Não foi possível carregar os dados. Isso não significa que não há registros.', retry);
  document.querySelector('.df-sitebar')?.after(box);
};
