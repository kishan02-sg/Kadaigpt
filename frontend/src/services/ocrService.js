// OCR Processing Service
// Enhanced bill extraction using image analysis

class OCRService {
    constructor() {
        this.baseUrl = '/api/v1'
    }

    // Process image and extract bill data
    async processImage(imageFile, language = 'en') {
        const formData = new FormData()
        formData.append('file', imageFile)
        formData.append('language', language)

        try {
            const token = localStorage.getItem('kadai_token')

            // Call the correct backend endpoint: /ocr/process
            const response = await fetch(`${this.baseUrl}/ocr/process`, {
                method: 'POST',
                headers: token ? { 'Authorization': `Bearer ${token}` } : {},
                body: formData
            })

            if (response.ok) {
                const data = await response.json()
                return this.processAPIResponse(data)
            } else {
                const errorData = await response.json().catch(() => ({}))
                console.error('OCR API error:', errorData)
                throw new Error(errorData.detail || 'OCR processing failed')
            }
        } catch (error) {
            console.error('OCR service error:', error)
            throw error // Don't use fallback - let user know there was an error
        }
    }

    // Process API response into usable format
    processAPIResponse(data) {
        // Backend returns items with: name, quantity, unit_price, total, confidence, needs_review
        if (data.items && data.items.length > 0) {
            return {
                success: data.success !== false,
                confidence: Math.round((data.overall_confidence || 0.85) * 100),
                ocrId: data.ocr_id, // For later verification
                items: data.items.map((item, idx) => ({
                    id: idx + 1,
                    name: this.cleanProductName(item.name),
                    quantity: parseFloat(item.quantity) || 1,
                    unit: item.unit || 'pcs',
                    price: parseFloat(item.unit_price) || parseFloat(item.price) || 0,
                    total: parseFloat(item.total) || 0,
                    confidence: Math.round((item.confidence || 0.8) * 100),
                    needsReview: item.needs_review || false,
                    originalText: item.original_text || ''
                })),
                customerName: data.customerName || data.customer_name || '',
                customerPhone: data.customerPhone || data.phone || '',
                date: data.extracted_date || data.date || new Date().toISOString().split('T')[0],
                total: data.extracted_total || data.total || this.calculateTotal(data.items),
                rawText: data.raw_text || '',
                suggestions: data.suggestions || [],
                processingTimeMs: data.processing_time_ms,
                // True when the backend ran the simulated demo path (no Gemini key).
                isDemo: data.is_demo === true,
                demoNote: data.demo_note || ''
            }
        }

        return {
            success: false,
            error: 'No items extracted',
            items: []
        }
    }

    // Clean and normalize product name
    cleanProductName(name) {
        if (!name) return 'Unknown Item'

        // Remove special characters and extra spaces
        let cleaned = name.replace(/[^\w\s\-\.]/g, ' ')
            .replace(/\s+/g, ' ')
            .trim()

        // Capitalize first letter of each word
        cleaned = cleaned.split(' ')
            .map(word => word.charAt(0).toUpperCase() + word.slice(1).toLowerCase())
            .join(' ')

        return cleaned || 'Unknown Item'
    }

    // Calculate total from items
    calculateTotal(items) {
        return items.reduce((sum, item) => {
            const qty = parseFloat(item.quantity) || 1
            const price = parseFloat(item.price) || 0
            return sum + (qty * price)
        }, 0)
    }

    // Extract text patterns from OCR result
    extractPatterns(text) {
        const patterns = {
            // Price patterns: ₹120, Rs.120, 120.00
            prices: text.match(/[₹Rs\.]*\s*(\d+\.?\d*)/g) || [],
            // Quantity patterns: 2kg, 1.5 L, 500g
            quantities: text.match(/(\d+\.?\d*)\s*(kg|g|L|ml|pcs|pack)/gi) || [],
            // Phone patterns
            phone: text.match(/[6-9]\d{9}/)?.[0] || '',
            // Date patterns
            date: text.match(/\d{1,2}[\/\-]\d{1,2}[\/\-]\d{2,4}/)?.[0] || '',
            // GST patterns
            gstin: text.match(/\d{2}[A-Z]{5}\d{4}[A-Z]{1}[A-Z\d]{1}[Z]{1}[A-Z\d]{1}/)?.[0] || ''
        }

        return patterns
    }

    // Validate and clean extracted items
    validateItems(items) {
        return items.filter(item => {
            // Must have name
            if (!item.name || item.name.trim().length < 2) return false
            // Price must be positive
            if (typeof item.price !== 'number' || item.price < 0) return false
            // Quantity must be positive  
            if (typeof item.quantity !== 'number' || item.quantity <= 0) return false
            return true
        }).map((item, idx) => ({
            ...item,
            id: idx + 1,
            name: this.cleanProductName(item.name),
            quantity: Math.round(item.quantity * 100) / 100,
            price: Math.round(item.price * 100) / 100
        }))
    }
}

const ocrService = new OCRService()
export default ocrService
