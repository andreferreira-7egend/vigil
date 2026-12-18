import { build } from 'esbuild'
import { copyFile, mkdir } from 'node:fs/promises'

const outdir = '../src/vigil/static'
await mkdir(outdir, { recursive: true })

await build({
  entryPoints: { dashboard: 'src/main.tsx' },
  outdir,
  bundle: true,
  minify: true,
  legalComments: 'external',
  jsx: 'automatic',
  external: ['/static/*'],
  define: { 'process.env.NODE_ENV': '"production"' },
})

const font = 'node_modules/@fontsource-variable/inter/'
await copyFile(font + 'files/inter-latin-wght-normal.woff2', outdir + '/inter.woff2')
await copyFile(font + 'LICENSE', outdir + '/inter-license.txt')
