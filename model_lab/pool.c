#include <stdint.h>
#include <stddef.h>
// Scan each topic membership once and keep a fixed-size, studio-distinct prefix.
void pick(size_t n, int width, const int32_t *row, const int32_t *topic,
          const int32_t *studio, const double *gain, int32_t *output,
          int32_t *counts, int32_t *members){
    for(size_t i=0; i<n; ++i){
        int g=row[i], t=topic[i];
        if(gain[g] < -1e17) continue;
        members[t]++;
        if(gain[g]<=0)continue;
        counts[t]++;
        int32_t *top=output+(size_t)t*width;
        int end=top[width-1];
        if(end>=0 && gain[g]<=gain[end])continue;
        int j=0;
        while(j<width && top[j]>=0 && studio[top[j]]!=studio[g])j++;
        if(j==width)j--;
        if(top[j]>=0 && gain[top[j]]>=gain[g])continue;
        while(j>0 && gain[top[j-1]]<gain[g]){
            top[j]=top[j-1];
            --j;
        }
        top[j]=g;
    }
}
