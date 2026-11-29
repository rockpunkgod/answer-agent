/* The installed Arial is read at runtime. The application ships no system font. */
#include <ft2build.h>
#include FT_FREETYPE_H
#include <string.h>

int aa_label_glyph(const unsigned char *font, unsigned int size, int code, int *metrics, unsigned char *pixels, unsigned int capacity) {
    FT_Library library;
    FT_Face face = NULL;
    if (FT_Init_FreeType(&library)) return 0;
    int success = !FT_New_Memory_Face(library,font,size,0,&face) &&
                  !FT_Set_Pixel_Sizes(face,0,22) && !FT_Load_Char(face,code,FT_LOAD_RENDER);
    if (success) {
        FT_GlyphSlot slot=face->glyph;
        FT_Bitmap *bitmap=&slot->bitmap;
        success = bitmap->pitch >= 0 && bitmap->width*bitmap->rows <= capacity;
        if (success) {
            metrics[0]=(int)bitmap->width;
            metrics[1]=(int)bitmap->rows;
            metrics[2]=slot->bitmap_left;
            metrics[3]=(int)((face->size->metrics.ascender+32)>>6)-slot->bitmap_top;
            metrics[4]=(int)((slot->advance.x+32)>>6);
            for (unsigned int i=0; i<bitmap->rows; ++i)
                memcpy(pixels + i*bitmap->width, bitmap->buffer + i*bitmap->pitch, bitmap->width);
        }
    }
    if (face) FT_Done_Face(face);
    FT_Done_FreeType(library);
    return success;
}
