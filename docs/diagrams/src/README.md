# Diagram source

`factory.js` draws `../../factory.svg` and `.png` from the text in it. Edit the text when
the skill or the default stages changes, then regenerate:

```bash
cd docs/diagrams/src && npm install && npm run build
```

Shapes come from rough.js, text is converted to paths with opentype.js (so the SVG needs no
fonts), and resvg renders the PNG. The font is Kalam, under the SIL Open Font License in
`fonts/OFL.txt`.
