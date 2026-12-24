#include <math.h>
#include <stddef.h>
/* Each tree starts at offsets[k]. Child numbers are relative to that root. */
void predict(size_t rows, size_t width, const float *x, int nt, const int *offsets,
             const double *nodes, double *out) {
    for(size_t i=0;i<rows;++i,x+=width) {
        double total=out[i];
        for(int k=0;k<nt;++k) {
            const double *root=nodes+5*offsets[k], *node=root;
            while(node[0]>=0) {
                const double value=x[(int)node[0]];
                int left=isnan(value) ? node[2]!=0 : value<=node[1];
                node=root+5*(int)node[left?3:4];
            }
            total+=node[1];
        }
        out[i]=total;
    }
}
