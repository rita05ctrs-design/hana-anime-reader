// French word -> ordered mouth shapes. Pure: no three.js, testable in Node.
const shape = (aa = 0, ih = 0, ou = 0, ee = 0, oh = 0) => ({ aa, ih, ou, ee, oh });
const CLOSED = shape();
const AA = shape(1), IH = shape(0, 1), OU = shape(0, 0, 1), EE = shape(0, 0, 0, 1), OH = shape(0, 0, 0, 0, 1);
const AA_ROUND = shape(0.7, 0, 0, 0, 0.35);
const EU = shape(0, 0, 0.55, 0, 0.55);

// A vowel + n/m is nasal only when no vowel or second n/m follows ("bon", not "bonne").
const NASAL = '(?![nmaàâeéèêëiîïoôuùûüy])';
const RULES = [ // order matters: longest groups first
  [`eau|au`, [OH]],
  [`oin${NASAL}`, [OU, EE]],
  [`(?:ain|ein)${NASAL}`, [EE]],
  [`œu|eu`, [EU]],
  [`o[uùû]`, [OU]],
  [`o[iî]`, [OU, AA]],
  [`(?:on|om)${NASAL}`, [OH]],
  [`(?:an|en|am|em)${NASAL}`, [AA_ROUND]],
  [`(?:in|im|un|um)${NASAL}`, [EE]],
  [`a[iî]|ei|[eéèêëæœ]`, [EE]],
  [`[aàâ]`, [AA]],
  [`[iîïy]`, [IH]],
  [`[oôö]`, [OH]],
  [`[uùûü]`, [OU]],
  [`[pbm]+`, [CLOSED]],
].map(([src, shapes]) => [new RegExp(`^(?:${src})`), shapes]);

const VOWEL = /[aàâeéèêëiîïoôöuùûüyæœ]/;

export function frenchVisemes(word) {
  const out = [];
  for (let w of String(word || '').toLowerCase().normalize('NFC').split(/[^a-zàâäæçéèêëîïôöœùûüÿ]+/)) {
    // shortcut: spelling rule only, so "-ent" nouns ("argent") lose their last vowel; a lexicon would fix it.
    const stem = w.replace(/(?<!m)ent$|es?$/, '');
    if (VOWEL.test(stem)) w = stem;
    while (w) {
      const rule = RULES.find(([re]) => re.test(w));
      if (!rule) { w = w.slice(1); continue; }
      for (const s of rule[1]) out.push({ shape: { ...s }, weight: s === CLOSED ? 0.35 : 1 / rule[1].length });
      w = w.slice(w.match(rule[0])[0].length);
    }
  }
  return out;
}
