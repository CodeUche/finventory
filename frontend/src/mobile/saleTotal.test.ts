import { describe, expect, it } from 'vitest'
import { koboText, lineKobo, totalKobo } from './saleTotal'

const line = (quantity: string, unitPrice: string, vatRate = '0', inclusive = false) => ({ quantity, unitPrice, vatRate, inclusive })

describe('sale total', () => {
  it('multiplies price by quantity with no VAT', () => {
    expect(koboText(lineKobo(line('4', '2500.0000')))).toBe('10000.00')
  })
  it('adds VAT on top', () => {
    expect(koboText(lineKobo(line('1', '1000', '7.5')))).toBe('1075.00')
  })
  it('does not add VAT when the price already holds it', () => {
    expect(koboText(lineKobo(line('2', '1075', '7.5', true)))).toBe('2150.00')
  })
  it('rounds half up to the kobo, line by line', () => {
    expect(koboText(lineKobo(line('1', '0.10', '7.5')))).toBe('0.11')
    expect(koboText(totalKobo([line('1', '0.10', '7.5'), line('1', '0.10', '7.5')]))).toBe('0.22')
  })
  it('handles fractional quantities', () => {
    expect(koboText(lineKobo(line('2.5', '1400')))).toBe('3500.00')
  })
  it('treats unreadable numbers as zero', () => {
    expect(koboText(lineKobo(line('abc', '10')))).toBe('0.00')
  })
})
