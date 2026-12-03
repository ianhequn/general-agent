const observer = new IntersectionObserver(entries => {
  for (const entry of entries) {
    if (!entry.isIntersecting) continue;
    entry.target.classList.add('revealed');
    observer.unobserve(entry.target);
  }
}, { threshold: 0.14 });

document.querySelectorAll('.cards article, .workflow-grid, .open-grid').forEach((element, index) => {
  element.style.setProperty('--reveal-delay', `${index * 90}ms`);
  observer.observe(element);
});
