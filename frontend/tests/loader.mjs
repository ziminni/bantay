// ponytail: native Node module.registerHooks resolves Vite's @/ alias + .ts extension without Vitest
import { existsSync, readFileSync } from 'node:fs'
import { registerHooks } from 'node:module'
import { resolve as resolvePath } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

const srcDir = resolvePath(fileURLToPath(new URL('..', import.meta.url)), 'src')

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier.startsWith('@/')) {
      const base = resolvePath(srcDir, specifier.slice(2))
      for (const candidate of [base, `${base}.ts`, `${base}.tsx`, `${base}/index.ts`]) {
        if (existsSync(candidate)) {
          return nextResolve(pathToFileURL(candidate).href, context)
        }
      }
    }
    if ((specifier.startsWith('./') || specifier.startsWith('../')) && context.parentURL) {
      const parentDir = resolvePath(fileURLToPath(context.parentURL), '..')
      const base = resolvePath(parentDir, specifier)
      if (!existsSync(base) && existsSync(`${base}.ts`)) {
        return nextResolve(pathToFileURL(`${base}.ts`).href, context)
      }
    }
    return nextResolve(specifier, context)
  },
  load(url, context, nextLoad) {
    if (url.endsWith('/src/config.ts')) {
      const raw = readFileSync(fileURLToPath(url), 'utf8').replaceAll(
        'import.meta.env.',
        '({}).',
      )
      return { format: 'module', shortCircuit: true, source: raw }
    }
    return nextLoad(url, context)
  },
})
