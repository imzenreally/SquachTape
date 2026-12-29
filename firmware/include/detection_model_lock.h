#pragma once
// The existing engine recursive mutex, never held over UART/NVS.
void detectionModelLock();
void detectionModelUnlock();
struct DetectionModelLock {
    DetectionModelLock() { detectionModelLock(); }
    ~DetectionModelLock() { detectionModelUnlock(); }
    DetectionModelLock(const DetectionModelLock&)=delete;
    DetectionModelLock& operator=(const DetectionModelLock&)=delete;
};
