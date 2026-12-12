import { useState } from 'react'
// html2canvas-pro = html2canvas yang mendukung warna modern (oklch) yang dipakai Tailwind v4.
// html2canvas biasa gagal dengan error: unsupported color function "oklch".
import html2canvas from 'html2canvas-pro'
import { jsPDF } from 'jspdf'
import { pageSlices } from '../lib/result'

// format: 'png' | 'pdf'
export default function ExportButton({ targetRef, fileName = 'hasil-analisis', format = 'png' }) {
  const [exporting, setExporting] = useState(false)

  const handleExport = async () => {
    if (!targetRef.current) return
    setExporting(true)
    try {
      // Di produksi CSS berupa berkas terpisah yang tidak sempat dimuat oleh salinan halaman
      // buatan html2canvas (hasilnya polos tanpa styling), jadi aturannya ditanam langsung.
      const css = [...document.styleSheets]
        .flatMap((sheet) => {
          try {
            return [...sheet.cssRules].map((rule) => rule.cssText)
          } catch {
            return [] // stylesheet beda domain tidak bisa dibaca
          }
        })
        .join('\n')

      const canvas = await html2canvas(targetRef.current, {
        backgroundColor: '#faf9f6',
        scale: 2,
        useCORS: true,
        // Hasil ekspor selalu dirender pada lebar desktop (672px = max-w-2xl),
        // supaya gambar/PDF dari HP tidak tampil sempit dan bertumpuk.
        onclone: async (doc, el) => {
          el.style.width = '672px'
          el.style.maxWidth = '672px'
          el.style.boxSizing = 'border-box'

          const style = doc.createElement('style')
          style.textContent = css
          const styleLoaded = new Promise((resolve) => {
            style.onload = style.onerror = resolve
            setTimeout(resolve, 3000)
          })
          doc.head.appendChild(style)
          await styleLoaded
          // Font harus siap sebelum posisi teks diukur, kalau tidak jarak antarkata jadi tidak rata.
          await Promise.allSettled(
            [...document.fonts]
              .filter((font) => font.status === 'loaded')
              .map((font) => doc.fonts.load(`${font.weight} 16px "${font.family.replace(/"/g, '')}"`)),
          )
        },
      })

      if (format === 'pdf') {
        const pdf = new jsPDF({ unit: 'pt', format: 'a4' })
        const pw = pdf.internal.pageSize.getWidth()
        const ph = pdf.internal.pageSize.getHeight()
        const margin = 28
        pageSlices(canvas.width, canvas.height, pw, ph, margin).forEach((s, i) => {
          if (i > 0) pdf.addPage()
          const part = document.createElement('canvas')
          part.width = canvas.width
          part.height = s.sh
          part.getContext('2d').drawImage(canvas, 0, s.sy, canvas.width, s.sh, 0, 0, canvas.width, s.sh)
          // JPEG jauh lebih kecil daripada PNG untuk halaman teks panjang
          pdf.addImage(part.toDataURL('image/jpeg', 0.92), 'JPEG', margin, margin, s.dw, s.dh)
        })
        pdf.save(`${fileName}.pdf`)
      } else {
        const link = document.createElement('a')
        link.download = `${fileName}.png`
        link.href = canvas.toDataURL('image/png')
        link.click()
      }
    } catch (err) {
      console.error('Gagal export:', err)
      alert('Gagal membuat file: ' + (err?.message || 'kesalahan tidak diketahui'))
    } finally {
      setExporting(false)
    }
  }

  return (
    <button
      onClick={handleExport}
      disabled={exporting}
      className="text-ink-muted hover:text-ink underline decoration-rule-strong underline-offset-2 disabled:opacity-50"
    >
      {exporting ? 'Menyimpan…' : format === 'pdf' ? 'Unduh PDF' : 'Unduh gambar'}
    </button>
  )
}
