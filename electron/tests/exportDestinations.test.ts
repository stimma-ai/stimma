import assert from 'node:assert/strict'
import test from 'node:test'
import fs from 'node:fs'
import path from 'node:path'

import {
  canUseFolder, grantFolder, loadGrantedFolders, makeNewFolder, requireGrantedFile, requireGrantedFolder, writeNewFile,
} from '../src/exportDestinations.ts'
import { makeScratchDir } from './scratch.mjs'

test('files exported together under one name all survive', async t => {
  const { dir, cleanup } = makeScratchDir('export-test-')
  t.after(cleanup)
  fs.writeFileSync(path.join(dir, 'a.png'), 'already here')
  const paths = await Promise.all([1, 2, 3].map(n => writeNewFile(dir, 'a.png', Buffer.from(String(n)))))
  assert.equal(new Set(paths).size, 3)
  assert.equal(fs.readFileSync(path.join(dir, 'a.png'), 'utf8'), 'already here')
  assert.deepEqual(paths.map(p => fs.readFileSync(p, 'utf8')), ['1', '2', '3'])
  assert.deepEqual(fs.readdirSync(dir).sort(), ['a (1).png', 'a (2).png', 'a (3).png', 'a.png'])
  const folders = await Promise.all([makeNewFolder(dir, 'v1.2'), makeNewFolder(dir, 'v1.2')])
  assert.deepEqual(folders.map(p => path.basename(p)).sort(), ['v1.2', 'v1.2 (1)'])
})

test('a picked folder stays usable after a restart, and nothing else becomes so', async t => {
  const { dir, cleanup } = makeScratchDir('export-test-')
  t.after(cleanup)
  const picked = path.join(dir, 'picked')
  const other = path.join(dir, 'other')
  fs.mkdirSync(picked)
  fs.mkdirSync(other)
  loadGrantedFolders(dir)
  assert.equal(await canUseFolder(picked), false)
  grantFolder(picked)
  loadGrantedFolders(dir)
  assert.equal(await canUseFolder(picked), true)
  assert.equal(await canUseFolder(other), false)
  assert.throws(() => requireGrantedFile(path.join(picked, 'existing.png')), 'a folder does not allow replacing its files')
  assert.throws(() => requireGrantedFolder(path.join(picked, '..', 'other')))
  fs.rmdirSync(picked)
  assert.equal(await canUseFolder(picked), false)
  fs.symlinkSync(other, picked, 'junction')
  assert.equal(await canUseFolder(picked), false, 'another folder took its place')
})
