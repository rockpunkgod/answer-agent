/* Compress each scanline with the window, memory and strategy used by Pillow.
 * Input contains one filter-byte prefix per row. */
#include <zlib.h>
#include <string.h>
unsigned int aa_deflate_rows(const unsigned char *data, unsigned int stride, unsigned int height,
                             unsigned char *out, unsigned int cap, int palette, unsigned int block) {
    z_stream stream;
    memset(&stream,0,sizeof(stream));
    if (deflateInit2(&stream,Z_DEFAULT_COMPRESSION,Z_DEFLATED,15,9,
                     palette ? Z_DEFAULT_STRATEGY:Z_FILTERED) != Z_OK) return 0;
    unsigned int row=0;
    int status=Z_OK;
    while (status == Z_OK && stream.total_out < cap) {
        if (!stream.avail_out) {
            stream.next_out = out + stream.total_out;
            unsigned int available = cap - (unsigned int)stream.total_out;
            stream.avail_out = available < block ? available : block;
        }
        if (stream.avail_in || row < height) {
            if (!stream.avail_in) {
                stream.next_in=(Bytef*)(data+(size_t)row*stride);
                stream.avail_in=stride;
                row++;
            }
            status=deflate(&stream,Z_NO_FLUSH);
        } else status=deflate(&stream,Z_FINISH);
    }
    const unsigned int bytes=(unsigned int)stream.total_out;
    deflateEnd(&stream);
    return status==Z_STREAM_END ? bytes:0;
}
