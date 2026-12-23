// Recherche, onglets et filtres. Tout se passe dans le navigateur :
// les fiches sont déjà dans la page, rien n'est envoyé ailleurs.

const FICHES_PAR_PAGE = 40;

const $ = (id) => document.getElementById(id);
// "Sécurité" et "securite" doivent donner le même résultat
const simplifier = (texte) =>
  texte.normalize("NFD").replace(/[\u0300-\u036f]/g, "").replace(/’/g, "'").toLowerCase();

const boutons = [...document.querySelectorAll(".onglets button")];
const jours = [...document.querySelectorAll(".jour")];
const fiches = [...document.querySelectorAll(".fiche")].map((element) => ({
  element,
  // le titre, la rubrique, l'analyse et l'impact, sans les intitulés communs à toutes les fiches
  texte: simplifier([...element.querySelectorAll("h3, p")].map((e) => e.textContent).join(" ")),
  onglets: element.dataset.onglets.split(" "),
  date: element.dataset.date,
  source: element.dataset.source,
}));

let onglet = "tout";
let limite = FICHES_PAR_PAGE;

function dateLimite(nombreDeJours) {
  const d = new Date();
  d.setDate(d.getDate() - nombreDeJours);
  const deux = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${deux(d.getMonth() + 1)}-${deux(d.getDate())}`;
}

function afficher() {
  const mots = simplifier($("mots").value).split(/\s+/).filter(Boolean);
  const depuis = $("periode").value ? dateLimite(Number($("periode").value)) : "";
  const source = $("source").value;

  // fiches qui répondent à la recherche et aux filtres, tous onglets confondus
  const trouvees = fiches.filter((f) =>
    f.date >= depuis &&
    (!source || f.source === source) &&
    mots.every((mot) => f.texte.includes(mot)));
  const dansOnglet = trouvees.filter((f) => onglet === "tout" || f.onglets.includes(onglet));
  const visibles = new Set(dansOnglet.slice(0, limite));

  fiches.forEach((f) => { f.element.hidden = !visibles.has(f); });
  jours.forEach((jour) => { jour.hidden = !jour.querySelector(".fiche:not([hidden])"); });

  boutons.forEach((b) => {
    const nom = b.dataset.onglet;
    b.setAttribute("aria-pressed", String(nom === onglet));
    b.querySelector("span").textContent =
      nom === "tout" ? trouvees.length : trouvees.filter((f) => f.onglets.includes(nom)).length;
  });

  const n = dansOnglet.length;
  const filtre = mots.length > 0 || depuis !== "" || source !== "";
  $("resultat").textContent = `${n} fiche${n > 1 ? "s" : ""}`;
  $("plus").hidden = n <= limite;
  $("vide").hidden = n > 0;
  $("effacer").hidden = !filtre;
  $("vide-texte").textContent = !filtre
    ? "Les prochaines fiches de cette branche apparaîtront ici après une mise à jour."
    : trouvees.length > 0
      ? "Rien dans cet onglet, mais d'autres onglets contiennent des résultats : leur nombre est indiqué à côté de leur nom."
      : "Essayez un autre mot, une période plus longue ou une autre source.";
}

function recommencer() {
  limite = FICHES_PAR_PAGE;
  afficher();
}

function choisirOnglet(nom) {
  onglet = boutons.some((b) => b.dataset.onglet === nom) ? nom : "tout";
  recommencer();
}

boutons.forEach((b) => b.addEventListener("click", () => {
  // l'onglet est gardé dans l'adresse (#cybersecurite) pour pouvoir le mettre en favori
  history.replaceState(null, "", `#${b.dataset.onglet}`);
  choisirOnglet(b.dataset.onglet);
  const haut = document.querySelector("main").offsetTop - document.querySelector("nav").offsetHeight;
  if (window.scrollY > haut) window.scrollTo(0, haut);
}));
window.addEventListener("hashchange", () => choisirOnglet(location.hash.slice(1)));

$("mots").addEventListener("input", recommencer);
$("periode").addEventListener("change", recommencer);
$("source").addEventListener("change", recommencer);
$("recherche").addEventListener("submit", (e) => e.preventDefault());
$("plus").addEventListener("click", () => { limite += FICHES_PAR_PAGE; afficher(); });
$("effacer").addEventListener("click", () => {
  $("mots").value = $("periode").value = $("source").value = "";
  recommencer();
  $("mots").focus();
});

choisirOnglet(location.hash.slice(1));
